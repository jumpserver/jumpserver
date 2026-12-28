import os
from copy import copy
from typing import Any

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from common.serializers import WritableNestedModelSerializer
from common.serializers.fields import LabeledChoiceField, ObjectRelatedField, ReadableHiddenField
from common.serializers.mixin import CommonBulkModelSerializer
from ops.const import GitRefType, GitSyncStatus, ProjectSourceType
from ops.models import Credential, CredentialKind, Project, Variable
from ops.serializers.variable import ProjectVariableSerializer
from ops.workspace_scope import WorkspaceResourceSerializerMixin
from .revision import RevisionFieldsMixin


class ManifestMetadataSerializer(serializers.Serializer):
    version = serializers.IntegerField(read_only=True)
    name = serializers.CharField(read_only=True)
    description = serializers.CharField(read_only=True)


class ProjectSerializer(RevisionFieldsMixin, WorkspaceResourceSerializerMixin, CommonBulkModelSerializer, WritableNestedModelSerializer):
    name = serializers.CharField(max_length=128, label=_('Name'))
    creator = ReadableHiddenField(default=serializers.CreateOnlyDefault(serializers.CurrentUserDefault()))
    path = serializers.FileField(required=False)
    manifest = ManifestMetadataSerializer(read_only=True, allow_null=True)
    initial_content = serializers.CharField(required=False, write_only=True, trim_whitespace=False,
                                            max_length=65536, label=_('Script content'))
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

    def to_internal_value(self, data: Any) -> dict:
        name = data.get('name', False)
        if not name and data.get('path'):
            # A deep QueryDict copy would try to copy temporary upload file handles.
            data = copy(data)
            data['name'] = os.path.splitext(data['path'].name)[0]
        return super().to_internal_value(data)

    def to_representation(self, instance: Project) -> dict:
        data = super().to_representation(instance)
        if instance.manifest and instance.latest_revision:
            # Reuse the editor's parameter format without persisting rows from Git.
            variables = [Variable(project=instance, **item) for item in instance.latest_revision.content['parameters']]
            data['variable'] = [
                {key: value for key, value in row.items() if key != 'id'}
                for row in ProjectVariableSerializer(variables, many=True, context=self.context).data
            ]
        return data

    def create(self, validated_data: dict) -> Project:
        validated_data.pop('initial_content', None)
        return super().create(validated_data)

    def validate(self, attrs: dict) -> dict:
        attrs = super().validate(attrs)
        self.validate_git(attrs)
        instance = self.instance if isinstance(self.instance, Project) else None
        kind = attrs.get('kind', getattr(instance, 'kind', 'playbook'))
        if 'initial_content' in attrs and (
            instance or kind != 'script' or attrs.get('source_type') == ProjectSourceType.git or attrs.get('path')
        ):
            raise serializers.ValidationError({'initial_content': _('Only for new built-in scripts')})
        if instance and instance.manifest:
            for field in ('variable', 'default_entry', 'kind'):
                if field in attrs:
                    raise serializers.ValidationError({field: _('Edit this field in .jumpserver/manifest.json')})
        if instance and kind != instance.kind and (not instance.is_git or instance.latest_revision_id):
            raise serializers.ValidationError({'kind': _('The project type cannot change')})
        if entry := attrs.get('default_entry'):
            from ops.playbook_entry import PlaybookEntryError, check_entry_name, check_script_name, project_entries
            try:
                if kind == 'script':
                    check_script_name(entry)
                else:
                    check_entry_name(entry)
                if instance and not instance.is_git:
                    _default, entries = project_entries(instance.work_dir, kind)
                    if not any(item['name'] == entry for item in entries):
                        raise PlaybookEntryError(_('Entry file not found: {}').format(entry))
            except PlaybookEntryError as exc:
                raise serializers.ValidationError({'default_entry': str(exc)}) from exc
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
            'workspace_id', 'kind', 'default_entry', 'initial_content', 'manifest',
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
    module = serializers.CharField(read_only=True)
    plays = serializers.IntegerField(read_only=True, label=_('Plays'))
    is_default = serializers.BooleanField(read_only=True, label=_('Default entry'))


class ProjectLayoutSerializer(serializers.Serializer):
    kind = serializers.CharField(read_only=True)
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


class ProjectCatalogSerializer(RevisionFieldsMixin):
    """Workspace project metadata without the contents or parameters of a script."""
    id = serializers.UUIDField(read_only=True)
    name = serializers.CharField(read_only=True, label=_('Name'))
    comment = serializers.CharField(read_only=True, allow_null=True, label=_('Comment'))
    created_by = serializers.CharField(read_only=True, label=_('Created by'))
    date_created = serializers.DateTimeField(read_only=True, label=_('Date created'))
    date_updated = serializers.DateTimeField(read_only=True, label=_('Date updated'))
    model = serializers.CharField(source='revision_type', read_only=True)
    kind = LabeledChoiceField(choices=Project.KIND_CHOICES, read_only=True, default='script',
                              label=_('Type'))
    source_type = LabeledChoiceField(choices=ProjectSourceType.choices, read_only=True,
                                     default=ProjectSourceType.builtin, label=_('Source type'))
    sync_status = LabeledChoiceField(choices=GitSyncStatus.choices, read_only=True, label=_('Sync status'))
    git_commit = serializers.CharField(read_only=True)
    sync_error = serializers.CharField(read_only=True)
    last_synced_at = serializers.DateTimeField(read_only=True, allow_null=True)
