import os
from typing import Any

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from common.serializers import WritableNestedModelSerializer
from common.serializers.fields import LabeledChoiceField, ObjectRelatedField, ReadableHiddenField
from common.serializers.mixin import CommonBulkModelSerializer
from ops.const import GitRefType, GitSyncStatus, ProjectSourceType
from ops.models import Credential, CredentialKind, Project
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
    source_type = LabeledChoiceField(
        choices=ProjectSourceType.choices, required=False, label=_('Source type'),
        help_text=_('Built-in files or a Git repository; chosen at creation'),
    )
    git_ref_type = LabeledChoiceField(choices=GitRefType.choices, required=False, label=_('Git ref type'))
    git_credential = ObjectRelatedField(
        queryset=Credential.objects.filter(kind=CredentialKind.git), attrs=('id', 'name'),
        required=False, allow_null=True, label=_('Git credential'),
    )
    sync_status = LabeledChoiceField(choices=GitSyncStatus.choices, read_only=True, label=_('Sync status'))
    git_host_key_fingerprints = serializers.SerializerMethodField(
        label=_('Host key fingerprints'), help_text=_('SSH host keys recorded by the first sync'),
    )

    def get_git_host_key_fingerprints(self, obj) -> list[dict]:
        from ops.git_sync import host_key_fingerprints
        return host_key_fingerprints(getattr(obj, 'git_host_key', '') or '')

    def to_internal_value(self, data):
        name = data.get('name', False)
        if not name and data.get('path'):
            data['name'] = parse_playbook_name(data['path'].name)
        return super().to_internal_value(data)

    def validate(self, attrs: dict) -> dict:
        attrs = super().validate(attrs)
        self.validate_git(attrs)
        return attrs

    def validate_git(self, attrs: dict) -> None:
        from ops.git_sync import GitError, check_git_ref, parse_git_url
        instance = self.instance if isinstance(self.instance, Project) else None
        current = instance.source_type if instance is not None else ProjectSourceType.builtin
        source = attrs.get('source_type', current)
        if instance is not None and source != instance.source_type:
            raise serializers.ValidationError({'source_type': _('The source of a project cannot change')})

        def value(name: str) -> Any:
            return attrs[name] if name in attrs else getattr(instance, name, None)

        if source != ProjectSourceType.git:
            for name in ('git_url', 'git_ref', 'git_credential', 'sync_before_run'):
                if attrs.get(name):
                    raise serializers.ValidationError({name: _('Only Git projects have this field')})
            return
        if attrs.get('path'):
            raise serializers.ValidationError({'path': _('Git projects take their files from the repository')})
        errors = {}
        try:
            attrs['git_url'] = parse_git_url(value('git_url') or '').url
        except GitError as e:
            errors['git_url'] = str(e)
        ref_type = value('git_ref_type') or GitRefType.branch
        attrs['git_ref_type'] = ref_type
        try:
            attrs['git_ref'] = check_git_ref(ref_type, value('git_ref') or '')
        except GitError as e:
            errors['git_ref'] = str(e)
        credential = value('git_credential')
        workspace = instance.workspace if instance is not None else self.get_target_workspace()
        if credential is not None and (workspace is None or credential.workspace_id != workspace.id):
            errors['git_credential'] = _('The credential is not in this workspace')
        if errors:
            raise serializers.ValidationError(errors)

    class Meta:
        model = Project
        git_read_only_fields = [
            'git_commit', 'last_synced_at', 'sync_status', 'sync_error', 'git_host_key_fingerprints',
        ]
        read_only_fields = [
            "id", "date_created", "date_updated", "created_by", "latest_revision", "has_unpublished_changes",
        ] + git_read_only_fields
        fields_m2m = ['variable']
        fields = read_only_fields + fields_m2m + [
            "id", 'path', "name", "comment", "creator",
            'create_method', 'vcs_url', 'workspace_id',
            'source_type', 'git_url', 'git_ref_type', 'git_ref', 'git_credential', 'sync_before_run',
        ]
        extra_kwargs = {
            'git_url': {'help_text': _('https://, ssh:// or user@host:path; credentials go in git_credential')},
            'git_ref': {'help_text': _('A branch or tag name, or a full commit SHA')},
            'sync_before_run': {
                'help_text': _('Sync before runs of job templates that use the latest revision'),
            },
            'git_commit': {'help_text': _('The commit of the last successful sync')},
        }


class GitRefsSerializer(serializers.Serializer):
    git_url = serializers.CharField(max_length=1024, label=_('Git URL'))
    git_credential = serializers.PrimaryKeyRelatedField(
        queryset=Credential.objects.filter(kind=CredentialKind.git), required=False, allow_null=True,
        label=_('Git credential'),
    )


class GitRefsResponseSerializer(serializers.Serializer):
    branches = serializers.ListField(child=serializers.CharField(), read_only=True, label=_('Branches'))
    tags = serializers.ListField(child=serializers.CharField(), read_only=True, label=_('Tags'))
    truncated = serializers.BooleanField(read_only=True, label=_('Truncated'))


class TaskIdSerializer(serializers.Serializer):
    task_id = serializers.CharField(read_only=True, label=_('Task id'))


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
