import base64
import hashlib
import json
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from ipaddress import IPv4Address, IPv4Network
from typing import TypedDict
from uuid import UUID

from django.db.models import Exists, OuterRef, Q, QuerySet
from django.utils import timezone
from oauth2_provider.models import get_refresh_token_model
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError
from rest_framework.status import HTTP_409_CONFLICT, HTTP_503_SERVICE_UNAVAILABLE

from authentication.models.client_login_session import ClientLoginSession
from authentication.models.private_access import PrivateAccessLease
from authentication.services.client_login_session import client_applications, client_session_deadline
from users.models import User


logger = logging.getLogger(__name__)
PRIVATE_NETWORKS = tuple(IPv4Network(cidr) for cidr in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16'))


class PrivateAccessUnavailable(APIException):
    status_code = HTTP_503_SERVICE_UNAVAILABLE
    default_detail = 'Private access is unavailable.'


class LeaseConflict(APIException):
    status_code = HTTP_409_CONFLICT
    default_detail = 'A different live device or session holds this lease.'


class LeaseResponse(TypedDict):
    lease_id: str
    address: str
    expires_at: str
    ttl_seconds: int
    server_public_key: str
    endpoint: str
    allowed_ips: list[str]
    service_url: str


class GatewayPeer(TypedDict):
    lease_id: str
    public_key: str
    address: str
    user_id: str
    session_id: str
    login_ip: str | None
    expires_at: str


def valid_key(value: object) -> bool:
    if not isinstance(value, str) or len(value) != 44:
        return False
    try:
        decoded = base64.b64decode(value, validate=True)
    except ValueError:
        return False
    return len(decoded) == 32 and any(decoded) and base64.b64encode(decoded).decode('ascii') == value


def private_access_mode() -> str:
    if not os.environ.get('JMS_PRIVATE_ACCESS_CONFIG'):
        return 'off'
    # Config-only installations predate pilot mode and require the tunnel.
    mode = os.environ.get('JMS_PRIVATE_ACCESS_MODE', 'private').strip().lower()
    if mode not in ('off', 'pilot', 'private'):
        raise PrivateAccessUnavailable()
    return mode


def enabled() -> bool:
    # Session lock must still revoke existing leases if a mode was mistyped.
    try:
        return private_access_mode() != 'off'
    except PrivateAccessUnavailable:
        return True


@dataclass(frozen=True)
class PrivateAccessConfig:
    endpoint: str
    server_public_key: str
    service_url: str
    service_ip: IPv4Address
    client_network: IPv4Network
    group_id: UUID
    gateway_token: str = field(repr=False)
    lease_seconds: int = 120

    def permits_address(self, address: IPv4Address) -> bool:
        return address in self.client_network and address not in (
            self.client_network.network_address, self.client_network.broadcast_address, self.service_ip,
        )

    @classmethod
    def load(cls) -> 'PrivateAccessConfig':
        path = os.environ.get('JMS_PRIVATE_ACCESS_CONFIG')
        if not path or private_access_mode() == 'off':
            raise NotFound()
        try:
            with open(path, encoding='utf-8') as stream:
                document = stream.read(8193)
            if len(document) > 8192:
                raise ValueError
            data = json.loads(document)
            network = IPv4Network(data['client_network'])
            ip = IPv4Address(data['service_ip'])
            host, port = data['endpoint'].rsplit(':', 1)
            endpoint = IPv4Address(host)
            port_number = int(port)
            ttl = data.get('lease_seconds', 120)
            key = data['server_public_key']
            secret = data['gateway_token']
            if not (
                24 <= network.prefixlen <= 30 and any(network.subnet_of(n) for n in PRIVATE_NETWORKS)
                and str(network) == data['client_network'] and str(ip) == data['service_ip']
                and ip in network and ip not in (network.network_address, network.broadcast_address)
                and data['service_url'] in (f'https://{ip}', f'https://{ip}/')
                and endpoint not in network and 0 < endpoint.packed[0] < 224 and 1 <= port_number <= 65535
                and not endpoint.is_loopback and not endpoint.is_link_local
                and os.environ.get('JMS_PRIVATE_ACCESS_VIP', str(ip)) == str(ip)
                and data['endpoint'] == f'{endpoint}:{port_number}'
                and isinstance(secret, str) and secret.isascii() and not any(c.isspace() for c in secret)
                and 32 <= len(secret) <= 256 and valid_key(key)
                and type(ttl) is int and 30 <= ttl <= 300
            ):
                raise ValueError
            return cls(data['endpoint'], key, data['service_url'].rstrip('/'), ip, network,
                       UUID(data['group_id']), secret, ttl)
        except (OSError, ValueError, TypeError, AttributeError, KeyError, RecursionError):
            # Never echo the document, its service credential or an invalid field.
            raise PrivateAccessUnavailable() from None


def require_lease_access(config: PrivateAccessConfig, session: ClientLoginSession | None) -> None:
    if session is None or session.is_locked or not User.objects.filter(
        pk=session.user.pk, groups__pk=config.group_id, is_active=True, is_service_account=False,
    ).exists():
        raise PermissionDenied('Private access is not permitted for this desktop session.')


def issue_lease(
    config: PrivateAccessConfig, session: ClientLoginSession, token_expires: datetime, public_key: str,
) -> LeaseResponse:
    """Caller holds client_session_control through commit, as do session lock and revoke."""
    if not valid_key(public_key) or public_key == config.server_public_key:
        raise ValidationError({'public_key': 'Expected a canonical WireGuard device public key.'})
    require_lease_access(config, session)

    now = timezone.now()
    leases = PrivateAccessLease.objects
    lease = leases.filter(session=session).first()
    if lease and (lease.expires_at <= now or not config.permits_address(IPv4Address(lease.address))):
        lease.delete()
        lease = None
    if lease and lease.public_key != public_key:
        raise LeaseConflict()
    if not lease:
        # A /30 has one client address. Reclaim stale identities under the
        # allocation lock, without scanning the whole pool on every renewal.
        valid_ids = list(live_leases(config, now).values_list('pk', flat=True))
        leases.exclude(pk__in=valid_ids).delete()
        if leases.filter(public_key=public_key).exists():
            raise LeaseConflict()
        used = {IPv4Address(value) for value in leases.values_list('address', flat=True)}
        available = next((ip for ip in config.client_network.hosts()
                          if ip not in used and config.permits_address(ip)), None)
        if available is None:
            raise PrivateAccessUnavailable('No private access addresses are available.')
        lease = PrivateAccessLease(session=session, public_key=public_key, address=str(available))
    deadline, _ = client_session_deadline(session)
    expires_at = min(t for t in (now + timedelta(seconds=config.lease_seconds),
                                  deadline, session.user.date_expired, token_expires) if t is not None)
    ttl = int((expires_at - timezone.now()).total_seconds())
    if ttl < 1:
        raise PermissionDenied('Desktop authorization expired.')
    is_new = lease._state.adding
    lease.expires_at = expires_at
    lease.save()
    if is_new:
        fingerprint = hashlib.sha256(base64.b64decode(public_key)).hexdigest()
        logger.info('Private access issued lease=%s user=%s session=%s device_sha256=%s address=%s',
                    lease.pk, session.user.pk, session.pk, fingerprint, lease.address)
    return {'lease_id': str(lease.pk), 'address': f'{lease.address}/32',
            'expires_at': expires_at.isoformat(), 'ttl_seconds': ttl, 'server_public_key': config.server_public_key,
            'endpoint': config.endpoint, 'allowed_ips': [f'{config.service_ip}/32'], 'service_url': config.service_url}


def release_lease(session: ClientLoginSession, reason: str) -> None:
    lease = PrivateAccessLease.objects.filter(session=session).only('pk').first()
    if lease:
        logger.info('Private access released lease=%s session=%s reason=%s', lease.pk, session.pk, reason)
        lease.delete()


def live_leases(config: PrivateAccessConfig, now: datetime) -> QuerySet[PrivateAccessLease]:
    # Check identity and authorization in one database snapshot, including token-family
    # revocations performed by DOT rather than the desktop logout endpoint.
    live_refresh = get_refresh_token_model().objects.filter(
        application_id=OuterRef('session__application_id'), token_family=OuterRef('session__token_family'),
        user_id=OuterRef('session__user_id'), revoked__isnull=True, access_token__isnull=False,
    )
    return PrivateAccessLease.objects.filter(
        Exists(live_refresh), expires_at__gt=now, session__is_locked=False, session__revoked_at__isnull=True,
        session__application__in=client_applications(), session__user__groups__pk=config.group_id,
        session__user__is_active=True, session__user__is_service_account=False,
    ).filter(Q(session__user__date_expired__isnull=True) | Q(session__user__date_expired__gt=now)).filter(
        Q(session__policy_expires_at__gt=now) | (Q(session__policy_expires_at__isnull=True) &
        (Q(session__expires_at__isnull=True) | Q(session__expires_at__gt=now)))
    )


def current_peers(config: PrivateAccessConfig) -> list[GatewayPeer]:
    rows = live_leases(config, timezone.now()).values(
        'id', 'public_key', 'address', 'expires_at', 'session_id', 'session__user_id', 'session__ip',
    )
    return [{'lease_id': str(row['id']), 'public_key': row['public_key'], 'address': row['address'] + '/32',
             'user_id': str(row['session__user_id']), 'session_id': str(row['session_id']),
             'login_ip': row['session__ip'], 'expires_at': row['expires_at'].isoformat()}
            for row in rows if config.permits_address(IPv4Address(row['address']))]
