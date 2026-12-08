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


def can_use_agent_account(token: "ConnectionToken", account: Account, transfer_actions: int | None = None) -> bool:
    if account.username == 'vncuser' and not account.privileged:
        return True
    permed = token.get_user_permed_account(token.user, token.asset, str(account.pk), Protocol.svnc)
    actions = token.actions if transfer_actions is None else transfer_actions
    required = ActionChoices.connect | (actions & ActionChoices.transfer())
    return bool(permed and getattr(permed, 'date_expired', timezone.now()) > timezone.now() and
                ActionChoices.contains(getattr(permed, 'actions', 0), required))


def select_agent_credentials(token: "ConnectionToken", *, transfer_actions: int | None = None) -> tuple[str, str]:
    candidates = Account.objects.filter(
        asset=token.asset, org_id=token.org_id, is_active=True, secret_type=SecretType.SSH_KEY,
    ).exclude(username='').defer('_secret')
    for group in (candidates.filter(username='vncuser'), candidates.exclude(username='vncuser')):
        selected = None
        for account in group:
            if not can_use_agent_account(token, account, transfer_actions):
                continue
            try:
                key = account.secret  # Resolves local, vaulted and template-following accounts.
            except (VaultSecretNotFoundException, ValidationError):
                continue
            if not key or not validate_ssh_private_key(key):
                continue
            if selected:
                raise ValidationError(_('Multiple SSH key accounts match the SVNC agent. '
                                        'Use the agent username vncuser or keep one eligible SSH key account.'))
            selected = (account.full_username, key)
        if selected:
            return selected
    raise ValidationError(_('Add an active SSH key account with a usable private key to this asset.'))


def get_svnc_credentials(token, caller):
    terminal = getattr(caller, 'terminal', None)
    components = {'web_gui': ('koko', 'lion'), 'svnc_client': ('nec',)}
    if (not getattr(caller, 'is_service_account', False) or not terminal
            or terminal.type not in components.get(token.connect_method, ()) or terminal.is_deleted or not terminal.is_active
            or not caller.has_perm('authentication.view_superconnectiontokensecret')):
        raise PermissionDenied(_('This component cannot retrieve the SVNC agent credentials.'))
    if getattr(token.account_object, 'secret_type', None) != SecretType.PASSWORD:
        raise ValidationError(_('Select a password account for the SVNC desktop.'))
    asset = token.asset
    protocol = asset.platform.protocols.filter(name=Protocol.svnc).first()
    if (asset.org_id != token.org_id or not protocol or not asset.protocols.filter(name=Protocol.svnc).exists()):
        raise ValidationError(_('Enable SVNC on the asset platform first.'))
    username, private_key = select_agent_credentials(token)
    return {'ssh_username': username, 'ssh_private_key': private_key, 'vnc_port': protocol.setting.get('vnc_port', 5900)}
