from requests.exceptions import RequestException

from authentication.backends.http import create_http_session
from common.utils import get_logger
from settings.oidc_settings import get_oidc_tls_settings

logger = get_logger(__file__)


def oidc_request(method, url, *, timeout=15, **kwargs):
    tls = get_oidc_tls_settings()
    with create_http_session(
        tls['AUTH_OPENID_CERT_VERIFY_MODE'], tls['AUTH_OPENID_CACERT_CONTENT']
    ) as session:
        return session.request(method, url, timeout=timeout, **kwargs)


def oidc_json(method, url, **kwargs):
    try:
        response = oidc_request(method, url, **kwargs)
        response.raise_for_status()
        data = response.json()
        if isinstance(data, dict):
            return data
    except (RequestException, ValueError) as exc:
        # Do not log the provider response: it can contain credentials and tokens.
        logger.debug('OIDC provider request failed (%s)', type(exc).__name__)
    return None
