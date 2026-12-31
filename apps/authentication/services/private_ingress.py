"""Resolve a private endpoint only at the trusted, single-hop JumpGate boundary."""
import os
import socket
from ipaddress import IPv4Address

from django.http import HttpRequest
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied
from rest_framework.request import Request

from .private_access import (
    PRIVATE_NETWORKS, PrivateAccessConfig, PrivateAccessUnavailable, live_leases, private_access_mode,
)


def is_gateway_peer(remote: str) -> bool:
    # Resolve the configured Docker service, never a name supplied by the caller.
    gateway = os.environ.get('JMS_PRIVATE_ACCESS_GATEWAY', 'jms_web')
    if not remote or not gateway:
        return False
    try:
        peers = socket.getaddrinfo(gateway, None, socket.AF_INET, socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        return False
    return any(peer[4][0] == remote for peer in peers)


def private_endpoint(request: HttpRequest | Request) -> str | None:
    if not os.environ.get('JMS_PRIVATE_ACCESS_CONFIG'):
        return None
    meta = request.META
    host = meta.get('HTTP_HOST', '')
    forwarded = meta.get('HTTP_X_FORWARDED_HOST', '')
    candidates = {h.split(':', 1)[0].rstrip('.') for h in (host, forwarded)}
    vip = os.environ.get('JMS_PRIVATE_ACCESS_VIP')
    if vip:
        if vip not in candidates:
            return None
    else:
        # Older overlays supply only core.json. Public names and addresses must
        # remain independent of reads of this optional file.
        for name in candidates:
            try:
                ip = IPv4Address(name)
            except ValueError:
                continue
            if any(ip in net for net in PRIVATE_NETWORKS):
                break
        else:
            return None
    try:
        if private_access_mode() == 'off':
            return None
        config = PrivateAccessConfig.load()
    except PrivateAccessUnavailable:
        if vip:
            raise
        return None
    vip = str(config.service_ip)
    if vip not in candidates:
        return None

    # The gateway overwrites both host headers, the scheme and a single client
    # IP. A Host match alone must never select ports for a signed RDP file.
    allowed = (vip, f'{vip}:443')
    if (host not in allowed or forwarded not in allowed or not request.is_secure()
            or meta.get('HTTP_X_FORWARDED_PROTO') != 'https'
            or not is_gateway_peer(meta.get('REMOTE_ADDR', ''))):
        raise PermissionDenied()
    try:
        client = IPv4Address(meta.get('HTTP_X_FORWARDED_FOR', ''))
    except ValueError:
        raise PermissionDenied() from None
    if not config.permits_address(client) or not live_leases(config, timezone.now()).filter(address=str(client)).exists():
        raise PermissionDenied()
    return vip
