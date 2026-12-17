import base64
import hashlib
import hmac
import unicodedata
from typing import TYPE_CHECKING, Any

from django.utils.translation import gettext_lazy as _
from rest_framework.exceptions import PermissionDenied, ValidationError

from accounts.const import SecretType
from assets.const import Protocol

if TYPE_CHECKING:
    from authentication.models import ConnectionToken
    from users.models import User


SVNC_FILE_PREFIX = 'svnc-file:'


def svnc_file_digest(ticket: str) -> str:
    # The file is the only copy of this bearer ticket. Token APIs only see a digest.
    digest = hashlib.sha256(ticket.encode()).digest()
    return SVNC_FILE_PREFIX + base64.urlsafe_b64encode(digest).decode('ascii')


def desktop_password(password: str) -> str:
    digest = hmac.digest(password.encode('utf-8'), b'JumpVNC/SVNC/RFB/v1', 'sha256')
    return base64.urlsafe_b64encode(digest[:6]).decode('ascii')


def get_svnc_credentials(token: 'ConnectionToken', caller: 'User | None', account: dict[str, Any]) -> dict[str, str | int]:
    terminal = getattr(caller, 'terminal', None)
    components = {'web_gui': ('koko', 'lion'), 'svnc_client': ('nec',)}
    if (caller is None or not getattr(caller, 'is_service_account', False) or not terminal
            or terminal.type not in components.get(token.connect_method, ()) or terminal.is_deleted or not terminal.is_active
            or not caller.has_perm('authentication.view_superconnectiontokensecret')):
        raise PermissionDenied(_('This component cannot retrieve the SVNC agent credentials.'))
    password = account.get('secret')
    if (getattr(token.account_object, 'secret_type', None) != SecretType.PASSWORD or
            account.get('username') != 'vncuser' or not isinstance(password, str) or len(password) < 8 or
            len(password.encode('utf-8')) > 1024 or any(unicodedata.category(c) == 'Cc' for c in password)):
        raise ValidationError({
            'code': 'svnc_invalid_credentials',
            'detail': _('Select the authorized vncuser password account for SVNC.'),
        })
    asset = token.asset
    protocol = asset.platform.protocols.filter(name=Protocol.svnc).first()
    if (asset.org_id != token.org_id or not protocol or not asset.protocols.filter(name=Protocol.svnc).exists()):
        raise ValidationError(_('Enable SVNC on the asset platform first.'))
    return {'ssh_username': 'vncuser', 'vnc_password': desktop_password(password),
            'vnc_port': protocol.setting.get('vnc_port', 5900)}
