"""Login ACL checks shared by job runs and other non-interactive asset access.

Kept in a stable module: the tickets file-transfer plugin imports it, and the job models
around it are being reorganized (design 11.2).
"""
from acls.models import LoginAssetACL

__all__ = ['match_rejected_login_asset_acl']


def match_rejected_login_asset_acl(user, assets, account, ip=None):
    """The first asset (and its ACL) where a login ACL rejects non-interactive access."""
    for asset in assets:
        acls = LoginAssetACL.filter_queryset(
            user=user, asset=asset, account_username=account
        )
        acl = LoginAssetACL.get_match_rule_acls(user, ip, acls)
        if not acl:
            continue
        if not acl.allows_noninteractive_for(user, account, asset):
            return asset, acl
    return None, None
