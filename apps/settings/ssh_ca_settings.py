from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from django.conf import settings


def get_ssh_ca_settings(fields):
    # Read the certificate, mode and credentials together while workers are
    # still receiving the individual settings change notifications.
    from .models import Setting
    values = {name: getattr(settings, name) for name, field in fields.items() if not field.read_only}
    for item in Setting.objects.filter(name__in=values):
        values[item.name] = item.cleaned_value
    return values


@dataclass(frozen=True)
class SSHCATrust:
    addr: str
    mode: str
    content: str
    ca_file: str
    builtin_only: bool


def ssh_ca_trust(config: object, changes: Mapping[str, Any] | None = None) -> SSHCATrust:
    """Resolve the same OpenBao trust source for the form, connection test and signer."""
    changes = changes or {}

    def current(name: str, default: str | bool = '') -> Any:
        if isinstance(config, dict):
            return config.get(name, getattr(settings, name, default))
        return getattr(config, name, default)

    addr = changes.get('SSH_CA_OPENBAO_ADDR', current('SSH_CA_OPENBAO_ADDR'))
    addr = (addr or current('VAULT_OPENBAO_ADDR') or settings.VAULT_OPENBAO_ADDR).rstrip('/')
    content = changes.get('SSH_CA_OPENBAO_CACERT_CONTENT') or current('SSH_CA_OPENBAO_CACERT_CONTENT')
    ca_file = current('SSH_CA_OPENBAO_CACERT_FILE')
    builtin_only = False
    if addr in ('http://openbao:8200', 'https://openbao:8200'):
        if not ca_file:
            ca_file = getattr(settings, 'VAULT_OPENBAO_CACERT_FILE', '')
            builtin_only = bool(ca_file)
        if ca_file:
            # The installer mounts a CA when the built-in service uses HTTPS.
            # Changing how the peer is verified must never downgrade transport.
            addr = 'https://openbao:8200'

    mode = changes.get('SSH_CA_OPENBAO_CERT_VERIFY_MODE')
    if not mode and 'SSH_CA_OPENBAO_VERIFY_TLS' not in changes:
        mode = current('SSH_CA_OPENBAO_CERT_VERIFY_MODE')
    if not mode:
        # Legacy installations and clients only have a verification switch.
        verify = changes.get('SSH_CA_OPENBAO_VERIFY_TLS', current('SSH_CA_OPENBAO_VERIFY_TLS', True))
        mode = 'custom_ca' if content or ca_file else 'system'
        if str(verify).lower() in ('0', 'false', 'no', 'off'):
            mode = 'none'
    return SSHCATrust(addr, mode, content, ca_file, builtin_only)
