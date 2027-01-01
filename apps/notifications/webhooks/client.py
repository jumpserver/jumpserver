"""HTTP client for webhook requests.

The host is resolved and checked once, then the connection is pinned to that
address so a DNS answer cannot change between the check and the request.
"""
import http.client
import socket
import ssl
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

from django.conf import settings

from .security import (
    MAX_BODY_BYTES, ForbiddenAddressError, WebhookValidationError, resolve_addresses,
    validate_webhook_url,
)

CONNECT_TIMEOUT = 3
READ_TIMEOUT = 5
MAX_RESPONSE_BYTES = 4096
ALLOWED_METHODS = ('POST', 'PUT', 'PATCH')


class WebhookRequestError(Exception):
    def __init__(self, reason: str, retryable: bool = True) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retryable = retryable


@dataclass(frozen=True)
class WebhookResponse:
    status: int
    body: bytes
    duration_ms: int


def send_request(method: str, url: str, headers: dict[str, str], content: bytes) -> WebhookResponse:
    """Send a prepared request. Callers validate administrator headers beforehand."""
    method = str(method).upper()
    if method not in ALLOWED_METHODS:
        raise WebhookRequestError('Webhook method is not allowed.', retryable=False)
    if len(content) > MAX_BODY_BYTES:
        raise WebhookRequestError('Webhook body is too large.', retryable=False)
    try:
        url = validate_webhook_url(url, resolve=False)
        parsed = urlsplit(url)
        port = parsed.port or (443 if parsed.scheme == 'https' else 80)
    except WebhookValidationError as exc:
        raise WebhookRequestError(str(exc), retryable=False) from exc
    hostname = parsed.hostname
    if not hostname:
        raise WebhookRequestError('Invalid webhook URL.', retryable=False)
    try:
        address = resolve_addresses(hostname, port)[0]
    except ForbiddenAddressError as exc:
        raise WebhookRequestError(str(exc), retryable=False) from exc
    except WebhookValidationError as exc:
        # DNS failures can be transient.
        raise WebhookRequestError(str(exc)) from exc

    hostname = hostname.encode('idna').decode('ascii')
    default_port = 443 if parsed.scheme == 'https' else 80
    host_header = f'[{hostname}]' if ':' in hostname else hostname
    if port != default_port:
        host_header = f'{host_header}:{port}'
    headers = {**headers, 'Host': host_header}
    path = parsed.path or '/'
    if parsed.query:
        path = f'{path}?{parsed.query}'

    if parsed.scheme == 'https':
        context = ssl.create_default_context()
        if not settings.VERIFY_EXTERNAL_SSL:
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
        connection = http.client.HTTPSConnection(hostname, port, timeout=READ_TIMEOUT, context=context)
    else:
        connection = http.client.HTTPConnection(hostname, port, timeout=READ_TIMEOUT)

    def create_connection(_target, timeout=None, source_address=None):
        sock = socket.create_connection((str(address), port), timeout=CONNECT_TIMEOUT, source_address=source_address)
        sock.settimeout(READ_TIMEOUT)
        return sock

    # Pin the checked address. http.client has no public hook for this.
    connection._create_connection = create_connection  # pyright: ignore[reportAttributeAccessIssue]
    started = time.monotonic()
    try:
        connection.request(method, path, body=content, headers=headers)
        response = connection.getresponse()
        body = response.read(MAX_RESPONSE_BYTES)
        status = response.status
        response.close()
    except (TimeoutError, socket.timeout) as exc:
        raise WebhookRequestError('Webhook request timed out.') from exc
    except ssl.SSLCertVerificationError as exc:
        raise WebhookRequestError('Webhook TLS certificate verification failed.', retryable=False) from exc
    except ValueError as exc:
        raise WebhookRequestError('Webhook request is invalid.', retryable=False) from exc
    except (OSError, http.client.HTTPException) as exc:
        raise WebhookRequestError('Webhook request failed.') from exc
    finally:
        connection.close()
    return WebhookResponse(status=status, body=body, duration_ms=int((time.monotonic() - started) * 1000))
