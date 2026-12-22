import logging
import time
from collections.abc import Callable
from typing import Any

from requests import Response

from requests.exceptions import ConnectTimeout

logger = logging.getLogger(__name__)

HTTPTimeout = float | tuple[float | None, float | None]
DEFAULT_TIMEOUT = (5, 15)  # Connect and read timeouts in seconds.
MAX_ATTEMPTS = 3


def request_with_timeout(
    request: Callable[..., Response], url: str, *, timeout: HTTPTimeout | None = None, **kwargs: Any,
) -> Response:
    """Only retry before a connection is established. A read timeout may follow delivery."""
    if timeout is None:
        timeout = DEFAULT_TIMEOUT
    for attempt in range(1, MAX_ATTEMPTS):
        try:
            return request(url, timeout=timeout, **kwargs)
        except ConnectTimeout:
            logger.warning('Connection timed out, retrying request (attempt %s/%s)', attempt, MAX_ATTEMPTS)
            time.sleep(2)
    return request(url, timeout=timeout, **kwargs)
