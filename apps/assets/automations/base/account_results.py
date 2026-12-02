"""Whitelisted account identities and outcomes from the current execution."""
from collections.abc import Mapping
from typing import Any, Literal, TypedDict, cast

SAFE_FIELDS = ('asset_id', 'asset_name', 'asset_address', 'account_id', 'name', 'username')


class AccountSnapshot(TypedDict):
    asset_id: str
    asset_name: str
    asset_address: str
    account_id: str
    name: str
    username: str
    privileged: bool | None


type AccountOutcome = Literal['success', 'failed']


class AccountExecutionRow(AccountSnapshot):
    id: str
    status: AccountOutcome
    error: str


def account_snapshot(
        detail: Mapping[str, Mapping[str, object] | None], execution_type: str,
) -> AccountSnapshot | None:
    """Never persist credentials or authentication configuration from inventory."""
    asset = detail.get('jms_asset') or {}
    account = detail.get('account' if execution_type == 'verify_account' else 'jms_account') or {}
    username = account.get('full_username') or account.get('username')
    if not asset.get('id') or not username:
        return None
    privileged = account.get('privileged')
    return {
        'asset_id': str(asset['id']),
        'asset_name': str(asset.get('name', '')),
        'asset_address': str(asset.get('origin_address') or asset.get('address', '')),
        'account_id': str(account.get('id') or ''),
        'name': str(account.get('name') or ''),
        'username': str(username),
        'privileged': privileged if isinstance(privileged, bool) else None,
    }


def execution_account_results(result: Mapping[str, Any] | None) -> list[AccountExecutionRow]:
    result = result or {}
    outcomes: dict[str, tuple[AccountOutcome, str]] = {
        str(target): ('success', '') for target in result.get('ok_assets', [])
    }
    for target, error in result.get('fail_assets', []):
        outcomes[str(target)] = ('failed', str(error))

    accounts = result.get('account_details', {})
    assets = result.get('asset_details', {})
    rows = []
    for target, (status, error) in outcomes.items():
        identity = {**assets.get(target, {}), **accounts.get(target, {})}
        if not identity:
            continue
        row: dict[str, object] = {key: str(identity.get(key) or '') for key in SAFE_FIELDS}
        row.update({
            'id': target, 'status': status, 'error': error,
            'privileged': identity.get('privileged') if isinstance(identity.get('privileged'), bool) else None,
        })
        rows.append(cast(AccountExecutionRow, row))
    return rows
