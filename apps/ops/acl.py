"""Login ACL checks shared by job runs and other non-interactive asset access.

Kept in a stable module: the tickets file-transfer plugin imports it, and the job models
around it are being reorganized (design 11.2).
"""
from typing import TYPE_CHECKING, Any, Iterable

from acls.models import LoginAssetACL

if TYPE_CHECKING:
    from assets.models import Asset
    from users.models import User

__all__ = ['match_rejected_login_asset_acl']


def match_rejected_login_asset_acl(
        user: 'User', assets: Iterable['Asset'], account: str, ip: str | None = None, *, accounts: dict | None = None,
) -> tuple['Asset | None', Any]:
    """The first asset (and its ACL) where a login ACL rejects non-interactive access."""
    for asset in assets:
        username = accounts.get(str(asset.id), account) if accounts else account
        acls = LoginAssetACL.filter_queryset(
            user=user, asset=asset, account_username=username
        )
        acl = LoginAssetACL.get_match_rule_acls(user, ip, acls)
        if not acl:
            continue
        if not acl.allows_noninteractive_for(user, username, asset):
            return asset, acl
    return None, None
