"""Inventory of jobs that run in a team workspace.

Team workspaces are authorized by their asset pool, not by the asset
permissions of whoever runs the job. Targets outside the pool are
excluded with a reason, and only accounts granted with the required
action can be used.
"""
import uuid
from collections import defaultdict
from collections.abc import Callable, Iterable
from typing import Any

from django.utils.translation import gettext as _

from accounts.models import Account
from assets.const import Protocol
from assets.models import Asset, Node, Protocol as AssetProtocol
from ops.const import WORKSPACE_ALL_ACCOUNTS, WorkspaceAssetAction
from ops.models import Workspace, WorkspaceAssetGrant
from ops.ansible import JMSInventory
from ops.models.job import JMSPermedInventory
from orgs.utils import tmp_to_org

__all__ = [
    'WorkspaceInventory', 'get_workspace_asset_accounts', 'expand_job_targets', 'check_workspace_upload_protocols',
    'get_workspace_account_usernames',
]

HostCallback = Callable[..., Any]
UPLOAD_PROTOCOLS = {Protocol.ssh, Protocol.sftp, Protocol.winrm}


def get_workspace_asset_accounts(workspace: Workspace, action: int) -> dict[uuid.UUID, set[str]]:
    """Granted account usernames per asset for grants that include the action.

    Node grants cover every asset currently under the node or its descendants.
    """
    mapping: dict[uuid.UUID, set[str]] = defaultdict(set)
    if not workspace.is_active:
        return {}
    with tmp_to_org(workspace.org_id):
        grants = WorkspaceAssetGrant.objects.valid().filter(workspace=workspace).select_related('node')
        for grant in grants:
            if grant.actions & action != action:
                continue
            if grant.asset_id:
                mapping[grant.asset_id].update(grant.accounts)
            elif grant.node:
                # Query the tree directly: the cached node mapping may lag behind changes.
                for asset_id in grant.node.get_all_assets().values_list('id', flat=True):
                    mapping[asset_id].update(grant.accounts)
    return dict(mapping)


def get_workspace_account_usernames(
        workspace: Workspace, assets: Iterable[Asset], action: int, query: str | None = None,
) -> list[str]:
    """Usable account usernames of the assets, once per asset (for hints)."""
    granted = get_workspace_asset_accounts(workspace, action)
    asset_ids = [asset.id for asset in assets if asset.id in granted]
    accounts = Account.objects.filter(asset_id__in=asset_ids, is_active=True)
    if query:
        accounts = accounts.filter(username__icontains=query)
    usernames = []
    for asset_id, username in accounts.values_list('asset_id', 'username').distinct():
        allowed = granted[asset_id]
        if WORKSPACE_ALL_ACCOUNTS in allowed or username in allowed:
            usernames.append(username)
    return usernames


def expand_job_targets(assets: Iterable[Asset], nodes: Iterable[Node]) -> list[Asset]:
    """Assets selected directly plus every asset under the selected nodes."""
    targets = {asset.id: asset for asset in assets}
    for node in nodes:
        for asset in node.get_all_assets():
            targets.setdefault(asset.id, asset)
    return list(targets.values())


def check_workspace_upload_protocols(host: dict, *, asset: Asset, **kwargs: Any) -> dict:
    if host.get('error'):
        return host
    protocols = set(AssetProtocol.objects.filter(asset=asset).values_list('name', flat=True))
    if not protocols & UPLOAD_PROTOCOLS:
        host['error'] = _(
            'Asset ({asset}) must have at least one of the following protocols added: SSH, SFTP, or WinRM'
        ).format(asset=asset.name)
    return host


class WorkspaceInventory(JMSPermedInventory):
    def __init__(
            self,
            workspace: Workspace,
            assets: Iterable[Asset],
            nodes: Iterable[Node],
            account_policy: str = 'privileged_first',
            account_prefer: str = 'root,Administrator',
            module: str | None = None,
            host_callback: HostCallback | None = None,
            action: int = WorkspaceAssetAction.execute,
    ) -> None:
        self.workspace = workspace
        self.granted_accounts = get_workspace_asset_accounts(workspace, action)
        self.extra_host_callback = host_callback
        targets = expand_job_targets(assets, nodes)
        # Skip JMSPermedInventory.__init__: it resolves targets with the user's permissions.
        JMSInventory.__init__(
            self, targets, account_policy, account_prefer, self.pool_host_callback, exclude_localhost=True,
        )
        self.user = None
        self.module = module
        self.assets_accounts_mapper = self.get_assets_accounts_mapper()

    def pool_host_callback(self, host: dict, *, asset: Asset, **kwargs: Any) -> dict:
        if asset.id not in self.granted_accounts:
            host['error'] = _('The asset is not in the workspace asset pool, or the pool does not allow this action')
            return host
        if self.extra_host_callback is not None:
            return self.extra_host_callback(host, asset=asset, **kwargs)
        return host

    def get_assets_accounts_mapper(self) -> dict[uuid.UUID, set[Account]]:
        mapper: dict[uuid.UUID, set[Account]] = defaultdict(set)
        asset_ids = [a for a in self.assets.values_list('id', flat=True) if a in self.granted_accounts]
        accounts = Account.objects.filter(asset_id__in=asset_ids, is_active=True)
        for account in accounts:
            granted = self.granted_accounts[account.asset_id]
            if WORKSPACE_ALL_ACCOUNTS in granted or account.username in granted:
                mapper[account.asset_id].add(account)
        return mapper
