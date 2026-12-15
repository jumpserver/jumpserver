from collections.abc import Mapping
from typing import Any

import requests
from django.conf import settings

from common.exceptions import JMSException
from common.utils import get_logger
from .base import BaseSMSClient, DEFAULT_HTTP_TIMEOUT, TimeoutType

logger = get_logger(__file__)


class CustomSMS(BaseSMSClient):
    default_timeout: TimeoutType = DEFAULT_HTTP_TIMEOUT

    def __init__(
        self,
        *,
        url: str | None = None,
        method: str | None = None,
        params: Mapping[str, str] | None = None,
        timeout: TimeoutType | None = None,
    ) -> None:
        self.url = settings.CUSTOM_SMS_URL if url is None else url
        self.method = settings.CUSTOM_SMS_REQUEST_METHOD if method is None else method
        self.params = settings.CUSTOM_SMS_API_PARAMS if params is None else params
        self.timeout = self.default_timeout if timeout is None else timeout

    @classmethod
    def new_from_settings(cls):
        return cls()

    @staticmethod
    def need_pre_check():
        return False

    def send_sms(self, phone_numbers: list[str], template_param: Mapping[str, Any], **kwargs: Any) -> None:
        phone_numbers_str = ','.join(phone_numbers)
        params = {}
        for k, v in self.params.items():
            params[k] = v.format(
                code=template_param.get('code'), phone_numbers=phone_numbers_str
            )

        logger.info('Custom SMS send: recipients=%s', len(phone_numbers))
        try:
            if self.method == 'post':
                response = requests.post(
                    url=self.url,
                    verify=settings.VERIFY_EXTERNAL_SSL,
                    timeout=self.timeout,
                    json=params,
                )
            else:
                response = requests.get(
                    url=self.url,
                    verify=settings.VERIFY_EXTERNAL_SSL,
                    timeout=self.timeout,
                    params=params,
                )
            response.raise_for_status()
        except Exception as exc:
            logger.error('Custom SMS request failed: %s', type(exc).__name__)
            raise JMSException('Custom SMS request failed') from None


client = CustomSMS
