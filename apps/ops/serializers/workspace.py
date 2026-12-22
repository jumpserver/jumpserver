from typing import Any

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from common.serializers.fields import LabeledChoiceField, ObjectRelatedField
from common.serializers.mixin import CommonModelSerializer
from ops.const import WorkspaceAction, WorkspaceRole, WorkspaceType
from ops.models import Workspace, WorkspaceMember
from ops.workspace import can_quick_run, get_workspace_role, has_workspace_perm
from orgs.models import Organization
from users.models import User, UserGroup

__all__ = ['WorkspaceSerializer', 'WorkspaceMemberSerializer']


def check_users_in_org(users: list[User], org_id: str) -> None:
    org = Organization.get_instance(org_id)
    if org is None:
        raise serializers.ValidationError(_('Organization not found'))
    member_ids = set(org.get_members().filter(id__in=[u.id for u in users]).values_list('id', flat=True))
    outsiders = [str(u) for u in users if u.id not in member_ids]
    if outsiders:
        raise serializers.ValidationError(
            _('Users are not members of the workspace organization: {users}').format(users=', '.join(outsiders))
        )


class WorkspaceSettingsSerializer(serializers.Serializer):
    allow_operator_quick_run = serializers.BooleanField(
        default=False, label=_('Operators can run quick jobs'),
        help_text=_('Let operators run ad hoc commands and upload files, not only saved jobs'),
    )


class WorkspaceSerializer(CommonModelSerializer):
    type = LabeledChoiceField(choices=WorkspaceType.choices, read_only=True, label=_('Type'))
    my_role = serializers.SerializerMethodField(label=_('My role'))
    my_actions = serializers.SerializerMethodField(
        label=_('My actions'), help_text=_('Workspace actions the current user may perform'),
    )
    can_quick_run = serializers.SerializerMethodField(label=_('Can run quick jobs'))
    members_amount = serializers.IntegerField(source='members.count', read_only=True, label=_('Members amount'))
    owners = ObjectRelatedField(
        source='owner_users', queryset=User.objects, many=True, required=False,
        attrs=('id', 'name', 'username'), label=_('Owners'),
        help_text=_('Initial owners of the team workspace. Defaults to the creator.'),
    )
    asset_approvers = ObjectRelatedField(
        queryset=User.objects, many=True, required=False, attrs=('id', 'name', 'username'),
        label=_('Asset request approvers'),
        help_text=_('Approve asset requests of this workspace. '
                    'Leave empty to let organization administrators approve them.'),
    )
    settings = WorkspaceSettingsSerializer(required=False, label=_('Settings'))

    class Meta:
        model = Workspace
        fields_mini = ['id', 'name', 'type']
        fields_small = fields_mini + [
            'org_id', 'org_name', 'is_active', 'my_role', 'my_actions', 'can_quick_run', 'members_amount', 'comment',
            'date_created', 'date_updated', 'created_by',
        ]
        fields = fields_small + ['asset_approvers', 'owners', 'settings']
        read_only_fields = [
            'type', 'org_id', 'org_name', 'my_role', 'my_actions', 'can_quick_run', 'members_amount',
            'date_created', 'date_updated', 'created_by',
        ]

    def get_my_role(self, obj: Workspace) -> dict[str, str] | None:
        request = self.context.get('request')
        if not request:
            return None
        role = get_workspace_role(obj, request.user)
        if not role:
            return None
        return {'value': role, 'label': str(WorkspaceRole(role).label)}

    def get_my_actions(self, obj: Workspace) -> list[str]:
        request = self.context.get('request')
        if not request:
            return []
        return [action for action in WorkspaceAction.values if has_workspace_perm(obj, request.user, action)]

    def get_can_quick_run(self, obj: Workspace) -> bool:
        request = self.context.get('request')
        return bool(request) and can_quick_run(obj, request.user)

    def validate_name(self, name: str) -> str:
        org_id = self.instance.org_id if self.instance else self.context.get('org_id', '')
        if self.instance and self.instance.is_personal:
            return name
        queryset = Workspace.objects.team().in_org(org_id).filter(name=name)
        if self.instance:
            queryset = queryset.exclude(id=self.instance.id)
        if queryset.exists():
            raise serializers.ValidationError(_('A workspace with this name already exists'))
        return name

    def validate_asset_approvers(self, approvers: list[User]) -> list[User]:
        org_id = self.instance.org_id if self.instance else self.context.get('org_id')
        if approvers and org_id:
            check_users_in_org(approvers, org_id)
        return approvers

    def validate_owners(self, owners: list[User]) -> list[User]:
        org_id = self.context.get('org_id')
        if owners and org_id:
            check_users_in_org(owners, org_id)
        return owners

    def create(self, validated_data: dict[str, Any]) -> Workspace:
        owners = validated_data.pop('owner_users', None)
        request = self.context['request']
        validated_data.update({'type': WorkspaceType.team, 'org_id': self.context['org_id']})
        workspace = super().create(validated_data)
        owners = owners or [request.user]
        WorkspaceMember.objects.bulk_create([
            WorkspaceMember(
                workspace=workspace, user=user, role=WorkspaceRole.owner,
                created_by=str(request.user), updated_by=str(request.user),
            )
            for user in {u.id: u for u in owners}.values()
        ])
        return workspace

    def update(self, instance: Workspace, validated_data: dict[str, Any]) -> Workspace:
        # Members are managed through the member API.
        validated_data.pop('owner_users', None)
        if 'settings' in validated_data:
            # Keep keys this version does not know about.
            validated_data['settings'] = {**(instance.settings or {}), **validated_data['settings']}
        return super().update(instance, validated_data)


class WorkspaceMemberSerializer(CommonModelSerializer):
    workspace = ObjectRelatedField(queryset=Workspace.objects.team(), label=_('Workspace'))
    user = ObjectRelatedField(
        queryset=User.objects, required=False, allow_null=True, default=None,
        attrs=('id', 'name', 'username'), label=_('User'),
    )
    user_group = ObjectRelatedField(
        queryset=UserGroup.objects, required=False, allow_null=True, default=None,
        label=_('User group'),
    )
    role = LabeledChoiceField(choices=WorkspaceRole.choices, default=WorkspaceRole.viewer, label=_('Role'))

    class Meta:
        model = WorkspaceMember
        fields = [
            'id', 'workspace', 'user', 'user_group', 'role',
            'date_created', 'date_updated', 'created_by',
        ]
        read_only_fields = ['date_created', 'date_updated', 'created_by']

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if self.instance:
            # Only the role of an existing membership can change.
            for field in ('workspace', 'user', 'user_group'):
                attrs.pop(field, None)
            return attrs

        workspace: Workspace = attrs['workspace']
        user = attrs.get('user')
        user_group = attrs.get('user_group')
        if bool(user) == bool(user_group):
            raise serializers.ValidationError(_('Specify either a user or a user group'))
        if user:
            check_users_in_org([user], workspace.org_id)
            exists = WorkspaceMember.objects.filter(workspace=workspace, user=user).exists()
        else:
            assert user_group is not None
            if user_group.org_id != workspace.org_id:
                raise serializers.ValidationError(
                    {'user_group': _('The user group does not belong to the workspace organization')}
                )
            exists = WorkspaceMember.objects.filter(workspace=workspace, user_group=user_group).exists()
        if exists:
            raise serializers.ValidationError(_('Already a member of this workspace'))
        return attrs
