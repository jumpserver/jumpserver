from typing import Any

from django.db.models import Model
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from assets.models import Asset, Node
from common.serializers.fields import (
    BitChoicesField, JSONManyToManyField, LabeledChoiceField, ObjectRelatedField,
)
from common.serializers.mixin import CommonModelSerializer
from workspaces.const import (
    WORKSPACE_ALL_ACCOUNTS, WORKSPACE_ASSET_REQUEST_MAX_ASSETS, WorkspaceAssetAction,
    WorkspaceAssetApproveType, WorkspaceAssetGrantOrigin, WorkspaceAssetRequestStatus,
)
from workspaces.models import (
    Workspace, WorkspaceAssetAutoApprovalRule, WorkspaceAssetGrant, WorkspaceAssetRequest,
)
from workspaces.asset_requests import get_user_approval_scope

__all__ = [
    'WorkspaceAssetGrantSerializer', 'WorkspaceAssetGrantCreateSerializer',
    'WorkspaceAssetRequestSerializer', 'WorkspaceAssetRequestProcessSerializer',
    'WorkspaceAssetAutoApprovalRuleSerializer',
]


class WorkspaceAssetActionField(BitChoicesField):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(choice_cls=WorkspaceAssetAction, **kwargs)


def account_list_field(**kwargs: Any) -> serializers.ListField:
    return serializers.ListField(
        child=serializers.CharField(max_length=128), allow_empty=False, label=_('Accounts'), **kwargs,
    )


def check_same_org(objs: list[Model], org_id: str, field: str) -> None:
    foreign = [str(o) for o in objs if str(getattr(o, 'org_id', '')) != org_id]
    if foreign:
        raise serializers.ValidationError({field: _(
            'These objects do not belong to the workspace organization: {objs}'
        ).format(objs=', '.join(foreign[:20]))})


def check_team_workspace(workspace: Workspace) -> Workspace:
    if not workspace.is_team:
        raise serializers.ValidationError(_('Only team workspaces have an asset pool'))
    return workspace


class WorkspaceAssetGrantSerializer(CommonModelSerializer):
    workspace = ObjectRelatedField(read_only=True, label=_('Workspace'))
    asset = ObjectRelatedField(read_only=True, attrs=('id', 'name', 'address'), label=_('Asset'))
    node = ObjectRelatedField(read_only=True, attrs=('id', 'name', 'full_value'), label=_('Node'))
    actions = WorkspaceAssetActionField(required=False, label=_('Actions'))
    accounts = account_list_field(required=False)
    origin = LabeledChoiceField(choices=WorkspaceAssetGrantOrigin.choices, read_only=True, label=_('Origin'))
    approve_type = LabeledChoiceField(
        choices=WorkspaceAssetApproveType.choices, read_only=True, label=_('Approval type'),
    )
    approved_by = ObjectRelatedField(read_only=True, label=_('Approved by'))
    approved_rule = ObjectRelatedField(read_only=True, label=_('Approval rule'))
    is_effective = serializers.BooleanField(read_only=True, label=_('Effective'))

    class Meta:
        model = WorkspaceAssetGrant
        fields = [
            'id', 'workspace', 'asset', 'node', 'accounts', 'actions', 'origin', 'approve_type',
            'request', 'approved_by', 'approved_rule', 'date_expired', 'is_active', 'is_effective',
            'comment', 'date_created', 'created_by',
        ]
        read_only_fields = ['request', 'date_created', 'created_by']


class WorkspaceAssetGrantCreateSerializer(serializers.Serializer):
    """Administrators add assets or nodes to a workspace in one call."""
    workspace = ObjectRelatedField(queryset=Workspace.objects.team(), label=_('Workspace'))
    assets = ObjectRelatedField(queryset=Asset.objects, many=True, required=False, label=_('Assets'))
    nodes = ObjectRelatedField(queryset=Node.objects, many=True, required=False, label=_('Nodes'))
    accounts = account_list_field()
    actions = WorkspaceAssetActionField(default=WorkspaceAssetAction.execute.value, label=_('Actions'))
    date_expired = serializers.DateTimeField(required=False, allow_null=True, label=_('Date expired'))
    comment = serializers.CharField(required=False, allow_blank=True, default='', label=_('Comment'))

    def validate_workspace(self, workspace: Workspace) -> Workspace:
        return check_team_workspace(workspace)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        assets, nodes = attrs.get('assets') or [], attrs.get('nodes') or []
        if not assets and not nodes:
            raise serializers.ValidationError(_('Select at least one asset or node'))
        org_id = attrs['workspace'].org_id
        check_same_org(assets, org_id, 'assets')
        check_same_org(nodes, org_id, 'nodes')
        if not attrs['actions']:
            raise serializers.ValidationError({'actions': _('Select at least one action')})
        return attrs

    def create(self, validated_data: dict[str, Any]) -> list[WorkspaceAssetGrant]:
        workspace: Workspace = validated_data['workspace']
        operator = str(self.context['request'].user)
        common = {
            'workspace': workspace, 'accounts': validated_data['accounts'],
            'actions': validated_data['actions'], 'date_expired': validated_data.get('date_expired'),
            'comment': validated_data.get('comment', ''), 'origin': WorkspaceAssetGrantOrigin.admin,
            'approved_by': self.context['request'].user, 'org_id': workspace.org_id,
            'created_by': operator, 'updated_by': operator,
        }
        grants = [WorkspaceAssetGrant(asset=a, **common) for a in validated_data.get('assets') or []]
        grants += [WorkspaceAssetGrant(node=n, **common) for n in validated_data.get('nodes') or []]
        return WorkspaceAssetGrant.objects.bulk_create(grants)


class WorkspaceAssetRequestSerializer(CommonModelSerializer):
    workspace = ObjectRelatedField(queryset=Workspace.objects.team(), label=_('Workspace'))
    assets = ObjectRelatedField(
        queryset=Asset.objects, many=True, attrs=('id', 'name', 'address'), label=_('Assets'),
    )
    accounts = account_list_field()
    actions = WorkspaceAssetActionField(required=False, label=_('Actions'))
    status = LabeledChoiceField(choices=WorkspaceAssetRequestStatus.choices, read_only=True, label=_('Status'))
    applicant = ObjectRelatedField(read_only=True, attrs=('id', 'name', 'username'), label=_('Applicant'))
    processed_by = ObjectRelatedField(read_only=True, label=_('Processed by'))
    processed_rule = ObjectRelatedField(read_only=True, label=_('Approval rule'))
    can_approve = serializers.SerializerMethodField(
        label=_('Can approve'), help_text=_('The request is pending and the current user may process it'),
    )

    class Meta:
        model = WorkspaceAssetRequest
        fields = [
            'id', 'workspace', 'applicant', 'applicant_display', 'assets', 'accounts', 'actions',
            'date_expired', 'reason', 'status', 'processed_by', 'processed_rule',
            'process_comment', 'date_processed', 'date_created', 'can_approve',
        ]
        read_only_fields = [
            'applicant_display', 'status', 'process_comment', 'date_processed', 'date_created',
        ]

    def validate_workspace(self, workspace: Workspace) -> Workspace:
        return check_team_workspace(workspace)

    def get_can_approve(self, obj: WorkspaceAssetRequest) -> bool:
        request = self.context.get('request')
        if request is None or obj.status != WorkspaceAssetRequestStatus.pending:
            return False
        # One lookup per response instead of one per row.
        approval = self.context.get('_approval')
        if approval is None:
            approval = self.context['_approval'] = get_user_approval_scope(request.user)
        has_perm, workspace_ids = approval
        return has_perm or obj.workspace_id in workspace_ids

    def validate_assets(self, assets: list[Asset]) -> list[Asset]:
        if not assets:
            raise serializers.ValidationError(_('Select at least one asset'))
        if len(assets) > WORKSPACE_ASSET_REQUEST_MAX_ASSETS:
            raise serializers.ValidationError(_('A request can include at most {count} assets').format(
                count=WORKSPACE_ASSET_REQUEST_MAX_ASSETS,
            ))
        return list({a.id: a for a in assets}.values())

    def validate_accounts(self, accounts: list[str]) -> list[str]:
        if WORKSPACE_ALL_ACCOUNTS in accounts:
            raise serializers.ValidationError(_('Request specific accounts instead of all accounts'))
        return sorted(set(accounts))

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        check_same_org(attrs['assets'], attrs['workspace'].org_id, 'assets')
        if attrs.get('actions') == 0:
            raise serializers.ValidationError({'actions': _('Select at least one action')})
        return attrs


class WorkspaceAssetRequestProcessSerializer(serializers.Serializer):
    comment = serializers.CharField(required=False, allow_blank=True, default='', max_length=1024)
    date_expired = serializers.DateTimeField(
        required=False, allow_null=True, label=_('Date expired'),
        help_text=_('Overrides the expiration requested by the applicant when approving'),
    )


class WorkspaceAssetAutoApprovalRuleSerializer(CommonModelSerializer):
    users = JSONManyToManyField(label=_('Applicants'))
    assets = JSONManyToManyField(label=_('Assets'))
    workspaces = ObjectRelatedField(
        queryset=Workspace.objects.team(), many=True, required=False, label=_('Workspaces'),
    )
    accounts = account_list_field(
        help_text=_('Account usernames that may be approved automatically. Use @ALL for any account.'),
    )
    actions = WorkspaceAssetActionField(required=False, label=_('Actions'))

    class Meta:
        model = WorkspaceAssetAutoApprovalRule
        fields = [
            'id', 'name', 'priority', 'is_active', 'users', 'workspaces', 'assets', 'accounts',
            'actions', 'max_days', 'comment', 'date_created', 'date_updated', 'created_by',
        ]
        read_only_fields = ['date_created', 'date_updated', 'created_by']

    def validate_workspaces(self, workspaces: list[Workspace]) -> list[Workspace]:
        org_id = self.context.get('org_id', '')
        foreign = [str(w) for w in workspaces if w.org_id != org_id]
        if foreign:
            raise serializers.ValidationError(_(
                'These objects do not belong to the workspace organization: {objs}'
            ).format(objs=', '.join(foreign)))
        return workspaces


class WorkspacePoolAssetSerializer(serializers.ModelSerializer):
    """An asset of the current workspace pool with its usable accounts."""
    platform = serializers.CharField(source='platform.name', read_only=True, label=_('Platform'))
    accounts = serializers.SerializerMethodField(label=_('Accounts'))

    class Meta:
        model = Asset
        fields = read_only_fields = ['id', 'name', 'address', 'platform', 'accounts']

    def get_accounts(self, obj: Asset) -> list[str]:
        granted: dict = self.context.get('granted_accounts', {})
        return sorted(granted.get(obj.id, ()))
