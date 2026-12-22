"""What the asset pool of a workspace grants.

Features read the pool through these helpers: the job center builds its
inventory from them, and other features (such as connections) can do the
same later.
"""
import uuid
from collections import defaultdict
from collections.abc import Iterable

from accounts.models import Account
from assets.models import Asset
from orgs.utils import tmp_to_org
from workspaces.const import WORKSPACE_ALL_ACCOUNTS
from workspaces.models import Workspace, WorkspaceAssetGrant

__all__ = ['get_workspace_asset_accounts', 'get_workspace_account_usernames']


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
