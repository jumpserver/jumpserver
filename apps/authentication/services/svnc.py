from typing import TYPE_CHECKING

from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from rest_framework.exceptions import PermissionDenied, ValidationError

from accounts.const import SecretType
from accounts.exceptions import VaultSecretNotFoundException
from accounts.models import Account
from assets.const import Protocol
from common.utils import validate_ssh_private_key
from perms.const import ActionChoices

if TYPE_CHECKING:
    from authentication.models import ConnectionToken
    from users.models import User


def has_agent_permission(token: "ConnectionToken", account: Account, transfer_actions: int | None = None) -> bool:
    permed = token.get_user_permed_account(token.user, token.asset, str(account.pk), Protocol.svnc)
    if not permed or permed.date_expired <= timezone.now():
        return False
    actions = token.actions if transfer_actions is None else transfer_actions
    required = ActionChoices.connect | (actions & ActionChoices.transfer())
    return ActionChoices.contains(permed.actions, required)


def select_agent_credentials(token: "ConnectionToken", *, transfer_actions: int | None = None,
                             selected: Account | None = None) -> tuple[str, str]:
    candidates = Account.objects.filter(
        asset=token.asset, org_id=token.org_id, is_active=True, secret_type=SecretType.SSH_KEY,
    ).exclude(username='').defer('_secret')
    if selected is not None:
        account = candidates.filter(pk=selected.pk).first()
        if account is None or not has_agent_permission(token, account, transfer_actions):
            raise PermissionDenied(_('No permission for the selected account.'))
        try:
            key = account.secret
        except VaultSecretNotFoundException as exc:
            raise ValidationError(_('Add an active SSH key account with a usable private key to this asset.')) from exc
        if not key or not validate_ssh_private_key(key):
            raise ValidationError(_('Add an active SSH key account with a usable private key to this asset.'))
        return account.full_username, key
    for group in (candidates.filter(username='vncuser'), candidates.exclude(username='vncuser')):
        match = None
        for account in group:
            default_agent = account.username == 'vncuser' and not account.privileged
            if not default_agent and not has_agent_permission(token, account, transfer_actions):
                continue
            try:
                key = account.secret  # Resolves local, vaulted and template-following accounts.
            except (VaultSecretNotFoundException, ValidationError):
                continue
            if not key or not validate_ssh_private_key(key):
                continue
            if match:
                raise ValidationError(_('Multiple SSH key accounts match the SVNC agent. '
                                        'Use the agent username vncuser or keep one eligible SSH key account.'))
            match = (account.full_username, key)
        if match:
            return match
    raise ValidationError(_('Add an active SSH key account with a usable private key to this asset.'))


def get_svnc_credentials(token: "ConnectionToken", caller: "User | None") -> dict:
    terminal = getattr(caller, 'terminal', None)
    components = {'web_gui': ('koko', 'lion'), 'svnc_client': ('nec',)}
    if (caller is None or not caller.is_service_account or not terminal
            or terminal.type not in components.get(token.connect_method, ()) or terminal.is_deleted or not terminal.is_active
            or not caller.has_perm('authentication.view_superconnectiontokensecret')):
        raise PermissionDenied(_('This component cannot retrieve the SVNC agent credentials.'))
    account = token.account_object
    kind = getattr(account, 'secret_type', None)
    if kind not in (SecretType.PASSWORD, SecretType.SSH_KEY):
        raise ValidationError(_('Unsupported account type.'))
    asset = token.asset
    protocol = asset.platform.protocols.filter(name=Protocol.svnc).first()
    if (asset.org_id != token.org_id or not protocol or not asset.protocols.filter(name=Protocol.svnc).exists()):
        raise ValidationError(_('Enable SVNC on the asset platform first.'))
    if kind == SecretType.SSH_KEY:
        if not isinstance(account, Account) or account._state.adding:
            raise PermissionDenied(_('No permission for the selected account.'))
        username, private_key = select_agent_credentials(token, selected=account)
        return {'ssh_username': username, 'ssh_private_key': private_key, 'desktop_session': True}
    username, private_key = select_agent_credentials(token)
    return {'ssh_username': username, 'ssh_private_key': private_key, 'vnc_port': protocol.setting.get('vnc_port', 5900)}
