import socket
import stat
from collections.abc import Callable
from functools import wraps
from pathlib import Path

from django.conf import settings
from django.http import HttpRequest, HttpResponse, HttpResponseNotFound
from django.utils.cache import add_never_cache_headers


ISSUER_SOCKET = Path('/run/jumpwaf-sso/issue.sock')


def gateway_issuer_available() -> bool:
    """Check the local issuer without issuing a ticket or trusting request headers."""
    if not settings.XPACK_ENABLED or not settings.JUMPGATE_SSO_ENABLED:
        return False
    try:
        # A crashed Web container can leave the socket inode behind. Never wait
        # for an occupied listen queue on a settings request.
        if not stat.S_ISSOCK(ISSUER_SOCKET.lstat().st_mode):
            return False
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.setblocking(False)
            return probe.connect_ex(str(ISSUER_SOCKET)) == 0
    except OSError:
        return False


def require_gateway_issuer(view: Callable[[HttpRequest], HttpResponse]) -> Callable[[HttpRequest], HttpResponse]:
    """Keep both SSO paths unavailable while Web is running NGINX."""
    @wraps(view)
    def dispatch(request: HttpRequest) -> HttpResponse:
        if gateway_issuer_available():
            return view(request)
        response = HttpResponseNotFound()
        add_never_cache_headers(response)
        return response

    return dispatch
