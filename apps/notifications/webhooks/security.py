"""Validation for administrator-supplied webhook targets.

Webhook URLs and headers come from system administrators and requests are
sent from inside the JumpServer network, so targets are restricted to HTTP(S)
endpoints that do not resolve to loopback, link-local or cloud metadata
addresses. Private networks stay allowed because on-premises receivers are the
common case.
"""
import ipaddress
import json
import re
import socket
from collections.abc import Iterable
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import URLValidator
from django.utils.translation import gettext_lazy as _

MAX_BODY_BYTES = 64 * 1024
MAX_TEMPLATE_DEPTH = 16
MAX_HEADERS = 32
PLACEHOLDER = re.compile(r'{{\s*([a-z][a-z0-9_]*(?:\.[a-z0-9_]+)*)\s*}}')
HEADER_NAME = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
HEADER_VALUE_CTL = re.compile(r'[\x00-\x08\x0a-\x1f\x7f]')
BLOCKED_HEADERS = frozenset({
    'connection', 'content-length', 'forwarded', 'host', 'keep-alive',
    'proxy-authenticate', 'proxy-authorization', 'te', 'trailer',
    'transfer-encoding', 'upgrade', 'via', 'x-http-method',
    'x-http-method-override', 'x-method-override', 'x-real-ip',
})
BLOCKED_HEADER_PREFIXES = ('proxy-', 'x-forwarded-', 'x-jms-')
BLOCKED_METADATA_ADDRESSES = frozenset({
    ipaddress.ip_address('100.100.100.200'),
    ipaddress.ip_address('169.254.169.254'),
    ipaddress.ip_address('fd00:ec2::254'),
})


class WebhookValidationError(ValueError):
    pass


class ForbiddenAddressError(WebhookValidationError):
    pass


def is_blocked_address(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    mapped = getattr(address, 'ipv4_mapped', None)
    if mapped:
        address = mapped
    return address in BLOCKED_METADATA_ADDRESSES or any((
        address.is_loopback, address.is_link_local, address.is_multicast,
        address.is_reserved, address.is_unspecified,
    ))


def resolve_addresses(hostname: str, port: int) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Resolve a host and reject it if any address is forbidden."""
    try:
        infos = socket.getaddrinfo(hostname, port, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise WebhookValidationError(_('The webhook host could not be resolved.')) from exc
    addresses = []
    for info in infos:
        try:
            address = ipaddress.ip_address(info[4][0])
        except ValueError as exc:
            raise WebhookValidationError(_('The webhook host could not be resolved.')) from exc
        mapped = getattr(address, 'ipv4_mapped', None)
        if mapped:
            address = mapped
        if is_blocked_address(address):
            raise ForbiddenAddressError(_('The webhook URL resolves to a forbidden address.'))
        if address not in addresses:
            addresses.append(address)
    if not addresses:
        raise WebhookValidationError(_('The webhook host could not be resolved.'))
    return addresses


def validate_webhook_url(value: str, resolve: bool = True) -> str:
    value = (value or '').strip()
    try:
        URLValidator(schemes=('http', 'https'))(value)
        parsed = urlsplit(value)
        port = parsed.port
    except (DjangoValidationError, TypeError, ValueError) as exc:
        raise WebhookValidationError(_('Enter a valid HTTP(S) URL.')) from exc
    if len(value) > 2048:
        raise WebhookValidationError(_('The webhook URL cannot exceed 2048 characters.'))
    if parsed.username is not None or parsed.password is not None:
        raise WebhookValidationError(_('URL credentials are not allowed.'))
    if parsed.fragment:
        raise WebhookValidationError(_('URL fragments are not allowed.'))
    if port == 0:
        raise WebhookValidationError(_('URL port must be between 1 and 65535.'))
    if not parsed.hostname:
        raise WebhookValidationError(_('Enter a valid HTTP(S) URL.'))
    if resolve:
        resolve_addresses(parsed.hostname, port or (443 if parsed.scheme == 'https' else 80))
    return value


def mask_webhook_url(value: str) -> str:
    """Show the scheme and host only. Paths and queries often embed bot tokens."""
    if not value:
        return ''
    try:
        parsed = urlsplit(value)
        host = parsed.hostname or ''
        port = parsed.port
    except ValueError:
        return '***'
    if ':' in host:
        host = f'[{host}]'
    if port:
        host = f'{host}:{port}'
    return urlunsplit((parsed.scheme, host, '/***', '', ''))


def validate_webhook_headers(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        raise WebhookValidationError(_('Request headers must be an object.'))
    if len(value) > MAX_HEADERS:
        raise WebhookValidationError(_('No more than 32 request headers are allowed.'))
    names = set()
    for name, content in value.items():
        if not isinstance(name, str) or not HEADER_NAME.fullmatch(name) or len(name) > 128:
            raise WebhookValidationError(_('Request header name is invalid.'))
        lower_name = name.lower()
        if lower_name in names:
            raise WebhookValidationError(_('Request header names must be unique.'))
        names.add(lower_name)
        if lower_name in BLOCKED_HEADERS or lower_name.startswith(BLOCKED_HEADER_PREFIXES):
            raise WebhookValidationError(_('Request header is reserved by JumpServer.'))
        if not isinstance(content, str) or len(content) > 4096:
            raise WebhookValidationError(_('Request header values must be strings up to 4096 characters.'))
        if HEADER_VALUE_CTL.search(content):
            raise WebhookValidationError(_('Request header values contain invalid control characters.'))
        try:
            content.encode('latin-1')
        except UnicodeEncodeError as exc:
            raise WebhookValidationError(
                _('Request header values must contain only ISO-8859-1 characters.')
            ) from exc
    if len(json.dumps(value, ensure_ascii=False).encode()) > 16 * 1024:
        raise WebhookValidationError(_('Request headers are too large.'))
    return value


def _validate_template_node(value: Any, roots: frozenset[str], depth: int = 1) -> None:
    if depth > MAX_TEMPLATE_DEPTH:
        raise WebhookValidationError(_('The body template is too deeply nested.'))
    if isinstance(value, dict):
        for key, child in value.items():
            if not isinstance(key, str) or '{{' in key or '}}' in key:
                raise WebhookValidationError(_('Body template keys must be static strings.'))
            _validate_template_node(child, roots, depth + 1)
    elif isinstance(value, list):
        for child in value:
            _validate_template_node(child, roots, depth + 1)
    elif isinstance(value, str):
        remainder = PLACEHOLDER.sub('', value)
        if any(token in remainder for token in ('{{', '}}', '{%', '%}', '{#', '#}')):
            raise WebhookValidationError(_('The body template contains an invalid expression.'))
        for match in PLACEHOLDER.finditer(value):
            if match.group(1).split('.', 1)[0] not in roots:
                raise WebhookValidationError(
                    _('Unknown body template variable: %s') % match.group(1)
                )


def validate_body_template(template: Any, roots: Iterable[str]) -> dict:
    """Allow a JSON object whose string values may reference ``{{ path }}`` variables."""
    if not isinstance(template, dict):
        raise WebhookValidationError(_('The body template must be a JSON object.'))
    try:
        size = len(json.dumps(template, ensure_ascii=False, separators=(',', ':')).encode())
    except (TypeError, ValueError) as exc:
        raise WebhookValidationError(_('The body template must contain valid JSON values.')) from exc
    if size > MAX_BODY_BYTES:
        raise WebhookValidationError(_('The body template cannot exceed 64 KiB.'))
    _validate_template_node(template, frozenset(roots))
    return template


def _context_value(context: dict, path: str) -> Any:
    value: Any = context
    for part in path.split('.'):
        value = value.get(part) if isinstance(value, dict) else None
    return value


def _string_value(value: Any) -> str:
    if value is None:
        return ''
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def render_body_template(template: dict, context: dict) -> dict:
    """Substitute variables without evaluating expressions.

    A string that is exactly one placeholder keeps the value's JSON type.
    Placeholders inside longer strings are stringified.
    """

    def render(value: Any) -> Any:
        if isinstance(value, dict):
            return {key: render(child) for key, child in value.items()}
        if isinstance(value, list):
            return [render(child) for child in value]
        if not isinstance(value, str):
            return value
        exact = PLACEHOLDER.fullmatch(value.strip())
        if exact:
            return _context_value(context, exact.group(1))
        return PLACEHOLDER.sub(lambda match: _string_value(_context_value(context, match.group(1))), value)

    return render(template)
