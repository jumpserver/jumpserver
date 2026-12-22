"""Requests and approvals for the asset pool of team workspaces.

A member's own asset permissions only decide what they may request (what
they can see when adding assets). Once a request is approved, manually by
an administrator or by an automatic approval rule, the grants stay valid
on their own: later permission changes of the applicant or the approver
do not affect them.
"""
import uuid
from collections.abc import Iterable
from datetime import datetime
from typing import TYPE_CHECKING

from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from rest_framework.exceptions import ValidationError

from assets.const import Protocol
from workspaces.const import (
    WORKSPACE_ALL_ACCOUNTS, WorkspaceAssetAction, WorkspaceAssetApproveType,
    WorkspaceAssetGrantOrigin, WorkspaceAssetRequestStatus,
)
from workspaces.models import Workspace, WorkspaceAssetAutoApprovalRule, WorkspaceAssetGrant, WorkspaceAssetRequest
from workspaces.notifications import WorkspaceAssetRequestPendingMsg, WorkspaceAssetRequestProcessedMsg
from orgs.utils import tmp_to_org
from perms.const import ActionChoices
from perms.utils.asset_perm import PermAssetAccountsBatchUtil

if TYPE_CHECKING:
    from assets.models import Asset
    from users.models import User

__all__ = [
    'APPROVE_PERM', 'get_requestable_usernames', 'check_request_within_permissions',
    'get_request_approvers', 'can_approve_request', 'get_user_approval_scope',
    'submit_request', 'approve_request', 'reject_request', 'cancel_request',
]

APPROVE_PERM = 'workspaces.approve_workspaceassetrequest'

UPLOAD_PROTOCOLS = {Protocol.ssh, Protocol.sftp, Protocol.winrm}


def get_requestable_usernames(
    user: 'User', assets: Iterable['Asset'], actions: int,
) -> dict[str, set[str]]:
    """Account usernames the user may request on each asset (by asset id string) for all actions."""
    assets = list(assets)
    util = PermAssetAccountsBatchUtil(user)
    result: dict[str, set[str]] | None = None
    requirements = []
    if actions & WorkspaceAssetAction.execute:
        requirements.append((ActionChoices.connect.value, None))
    if actions & WorkspaceAssetAction.upload:
        requirements.append((ActionChoices.upload.value, UPLOAD_PROTOCOLS))
    for action_required, protocols in requirements:
        mapping = {
            str(asset_id): set(usernames)
            for asset_id, usernames in util.get_permitted_account_usernames_map(
                assets, action_required, protocols_required=protocols,
            ).items()
        }
        if result is None:
            result = mapping
        else:
            result = {k: v & mapping.get(k, set()) for k, v in result.items()}
    return result or {}


def check_request_within_permissions(
    user: 'User', assets: list['Asset'], accounts: list[str], actions: int,
) -> None:
    """Members may only request assets and accounts they can see themselves."""
    if WORKSPACE_ALL_ACCOUNTS in accounts:
        raise ValidationError({'accounts': _('Request specific accounts instead of all accounts')})
    usernames_map = get_requestable_usernames(user, assets, actions)
    missing = [
        str(asset) for asset in assets
        if not set(accounts) <= usernames_map.get(str(asset.id), set())
    ]
    if missing:
        raise ValidationError({'assets': _(
            'You cannot request the selected accounts or actions on these assets: {assets}'
        ).format(assets=', '.join(missing[:20]))})


def get_request_approvers(workspace: 'Workspace') -> list['User']:
    """Approvers set on the workspace, or else the organization administrators."""
    from users.models import User

    approvers = workspace.asset_approvers.filter(is_active=True)
    if approvers.exists():
        return list(approvers)
    with tmp_to_org(workspace.org_id):
        admins = User.get_org_admins()
        if not admins.exists():
            admins = User.get_super_admins()
        return list(admins.filter(is_active=True).distinct())


def get_user_approval_scope(user: 'User') -> tuple[bool, set[uuid.UUID]]:
    """Whether the user approves every request of the current org, and the workspaces they approve."""
    if user.has_perm(APPROVE_PERM):
        return True, set()
    return False, set(Workspace.objects.filter(asset_approvers=user).values_list('id', flat=True))


def can_approve_request(user: 'User', workspace: 'Workspace') -> bool:
    if workspace.asset_approvers.filter(id=user.id).exists():
        return True
    return user.has_perm(APPROVE_PERM)


def notify_approvers(request: WorkspaceAssetRequest) -> None:
    for approver in get_request_approvers(request.workspace):
        WorkspaceAssetRequestPendingMsg(approver, request).publish_async()


def notify_applicant(request: WorkspaceAssetRequest) -> None:
    if request.applicant and request.applicant != request.processed_by:
        WorkspaceAssetRequestProcessedMsg(request.applicant, request).publish_async()


def match_auto_approval_rule(request: WorkspaceAssetRequest) -> WorkspaceAssetAutoApprovalRule | None:
    applicant = request.applicant
    if applicant is None:
        return None
    assets = list(request.assets.all())
    with tmp_to_org(request.workspace.org_id):
        rules = WorkspaceAssetAutoApprovalRule.objects.filter(is_active=True).order_by('priority', 'name')
        for rule in rules:
            if rule.matches(request, applicant, assets):
                return rule
    return None


def submit_request(request: WorkspaceAssetRequest) -> WorkspaceAssetRequest:
    """Approve a new request automatically when a rule covers it, or notify approvers."""
    rule = match_auto_approval_rule(request)
    if rule:
        approve_request(request, rule=rule, date_expired=rule.get_date_expired(request.date_expired))
    else:
        transaction.on_commit(lambda: notify_approvers(request))
    return request


def _ensure_pending(request: WorkspaceAssetRequest) -> None:
    if not request.is_pending:
        raise ValidationError(_('The request has already been processed'))


def approve_request(
    request: WorkspaceAssetRequest,
    user: 'User | None' = None,
    rule: WorkspaceAssetAutoApprovalRule | None = None,
    date_expired: datetime | None = None,
    comment: str = '',
) -> list[WorkspaceAssetGrant]:
    with transaction.atomic(), tmp_to_org(request.workspace.org_id):
        request = WorkspaceAssetRequest.objects.select_for_update().get(id=request.id)
        _ensure_pending(request)
        approve_type = WorkspaceAssetApproveType.auto if rule else WorkspaceAssetApproveType.manual
        operator = str(user) if user else str(rule)
        grants = [
            WorkspaceAssetGrant(
                workspace=request.workspace, asset=asset, accounts=list(request.accounts),
                actions=request.actions, origin=WorkspaceAssetGrantOrigin.request,
                approve_type=approve_type, request=request, approved_by=user, approved_rule=rule,
                date_expired=date_expired, org_id=request.workspace.org_id,
                created_by=operator, updated_by=operator,
            )
            for asset in request.assets.all()
        ]
        WorkspaceAssetGrant.objects.bulk_create(grants)
        request.status = WorkspaceAssetRequestStatus.approved
        request.processed_by = user
        request.processed_rule = rule
        request.process_comment = comment
        request.date_processed = timezone.now()
        request.save(update_fields=[
            'status', 'processed_by', 'processed_rule', 'process_comment', 'date_processed', 'date_updated',
        ])
        transaction.on_commit(lambda: notify_applicant(request))
    return grants


def _close_request(request: WorkspaceAssetRequest, status: str, user: 'User', comment: str = '') -> None:
    with transaction.atomic(), tmp_to_org(request.workspace.org_id):
        locked = WorkspaceAssetRequest.objects.select_for_update().get(id=request.id)
        _ensure_pending(locked)
        locked.status = status
        locked.processed_by = user
        locked.process_comment = comment
        locked.date_processed = timezone.now()
        locked.save(update_fields=['status', 'processed_by', 'process_comment', 'date_processed', 'date_updated'])
    request.refresh_from_db()


def reject_request(request: WorkspaceAssetRequest, user: 'User', comment: str = '') -> None:
    _close_request(request, WorkspaceAssetRequestStatus.rejected, user, comment)
    notify_applicant(request)


def cancel_request(request: WorkspaceAssetRequest, user: 'User') -> None:
    if request.applicant_id != user.id:
        raise ValidationError(_('Only the applicant can cancel the request'))
    _close_request(request, WorkspaceAssetRequestStatus.canceled, user)
