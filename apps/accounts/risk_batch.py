from uuid import UUID

from django.db import transaction
from django.db.models import Exists, F, OuterRef
from django.utils.translation import gettext
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.request import Request

from accounts.models import Account, AccountRisk, RiskChoice, SecretType
from accounts.permissions import RISK_ACTION_PERMISSIONS
from accounts.risk_handlers import RiskHandler
from accounts.utils import is_account_username_valid
from common.const import ConfirmOrIgnore
from orgs.utils import current_org
from users.models import User


STATUS_ACTIONS = ('close', 'ignore', 'reopen')
ACCOUNT_ACTIONS = {
    'delete_remote': (RiskChoice.long_time_no_login, RiskChoice.new_found),
    'delete_both': (RiskChoice.long_time_no_login,),
    'add_account': (RiskChoice.new_found,),
    'change_password_add': (RiskChoice.new_found, RiskChoice.long_time_password, RiskChoice.password_expired),
    'change_password': (
        RiskChoice.long_time_password, RiskChoice.weak_password, RiskChoice.password_expired,
        RiskChoice.leaked_password, RiskChoice.repeated_password,
    ),
    'delete_account': (RiskChoice.account_deleted,),
}
BATCH_ACTIONS = (*STATUS_ACTIONS, *ACCOUNT_ACTIONS)


def permitted_actions(request: Request) -> set[str]:
    user = request.user
    if current_org.is_root() or not isinstance(user, User) or not user.is_valid:
        return set()
    if not user.has_perms(['accounts.view_accountrisk', 'accounts.change_accountrisk']):
        return set()
    can_view_account = user.has_perm('accounts.view_account')
    return {
        action for action in BATCH_ACTIONS
        if (can_view_account or action in STATUS_ACTIONS or action == 'delete_remote')
        and user.has_perms(RISK_ACTION_PERMISSIONS[action])
    }


def available_actions(
    risk: str, status: str, username: str, has_account: bool, has_password: bool, permitted: set[str],
) -> list[str]:
    if risk not in RiskChoice.values:
        return []
    if status in (ConfirmOrIgnore.confirmed, ConfirmOrIgnore.ignored):
        return ['reopen'] if 'reopen' in permitted else []
    if status not in ('', ConfirmOrIgnore.pending):
        return []

    actions = [action for action in ('close', 'ignore') if action in permitted]
    if not username.strip() or not is_account_username_valid(username):
        return actions
    for action, risks in ACCOUNT_ACTIONS.items():
        if action not in permitted or risk not in risks:
            continue
        if action in ('add_account', 'change_password_add') and has_account:
            continue
        if action in ('delete_account', 'delete_both') and not has_account:
            continue
        if action == 'change_password' and not has_password:
            continue
        actions.append(action)
    return actions


def plan_risk_actions(request: Request, ids: list[UUID]) -> dict[UUID, list[str]]:
    permitted = permitted_actions(request)
    if not permitted:
        return {}
    accounts = Account.objects.filter(
        org_id=OuterRef('org_id'), asset_id=OuterRef('asset_id'), username=OuterRef('username'),
    )
    rows = AccountRisk.objects.filter(pk__in=ids, asset__org_id=F('org_id')).values(
        'id', 'risk', 'status', 'username',
        has_account=Exists(accounts),
        has_password=Exists(accounts.filter(secret_type=SecretType.PASSWORD)),
    )
    return {
        row['id']: available_actions(
            row['risk'], row['status'], row['username'], row['has_account'], row['has_password'], permitted,
        )
        for row in rows
    }


@transaction.atomic
def handle_risk_group(request: Request, ids: list[UUID], action: str) -> list[AccountRisk]:
    permitted = permitted_actions(request)
    if action not in permitted:
        raise PermissionDenied()
    if action in STATUS_ACTIONS and len(ids) != 1:
        raise ValidationError(gettext('Select one risk at a time for this action.'))

    queryset = AccountRisk.objects.filter(pk__in=ids, asset__org_id=F('org_id')).select_related('asset')
    risks = list(queryset.select_for_update().order_by('pk'))
    if not risks or len(risks) != len(ids) or len({(r.asset.pk, r.username) for r in risks}) != 1:
        raise ValidationError(gettext('Select risks for the same asset and username.'))

    # Handle new_found first so RiskHandler associates the new account with that risk.
    risks.sort(key=lambda r: r.risk != RiskChoice.new_found)
    first = risks[0]
    secret_types = set()
    if action in ACCOUNT_ACTIONS:
        secret_types = set(Account.objects.select_for_update().filter(
            asset=first.asset, username=first.username,
        ).values_list('secret_type', flat=True))
    for risk in risks:
        if not isinstance(risk.details, list) or action not in available_actions(
            risk.risk, risk.status, risk.username, bool(secret_types), SecretType.PASSWORD in secret_types, permitted,
        ):
            raise ValidationError(gettext('The selected action is no longer available for this risk.'))

    # Run the account operation and its confirmation once, then record each selected risk.
    handler = RiskHandler(asset=first.asset, username=first.username, request=request)
    handler.handle(action, first.risk)
    for risk in risks[1:]:
        handler.risk = risk.risk
        handler.update_risk_if_need(action)

    # Deleting an account or a discovery record can cascade to its risks.
    remaining = queryset.in_bulk()
    return [remaining[pk] for pk in ids if pk in remaining]
