import urllib.parse

from typing import Any

import requests
from django.conf import settings

from common.sdk.http import request_with_timeout


def get_loki_client():
    # TODO: 补充 auth 认证相关
    return LokiClient(base_url=settings.LOKI_BASE_URL)


# https://grafana.com/docs/loki/latest/reference/loki-http-api/

class LokiClient(object):
    query_range_url = '/loki/api/v1/query_range'
    tail_url = '/loki/api/v1/tail'

    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip('/')

    def query_range(self, query: str, start: int | str, end: int | str, limit: int = 100) -> dict[str, Any]:
        params = {
            'query': query,
            'start': start,
            'end': end,
            'limit': limit,
        }
        url = f"{self.base_url}{self.query_range_url}"
        response = request_with_timeout(requests.get, url, params=params, timeout=(5, 30))
        if response.status_code != 200:
            raise Exception(response.text)
        return response.json()

    def tail_ws_url(self, query: str, limit: int = 100) -> str:
        data = {'query': query, 'limit': limit}
        params = urllib.parse.urlencode(data)
        ws_url = f"ws://{self.base_url[7:]}"
        if self.base_url.startswith('https://'):
            ws_url = f"wss://{self.base_url[8:]}"
        return f"{ws_url}{self.tail_url}?{params}"

    def create_tail_ws(self, query: str, limit: int = 100) -> 'LokiTailWs':
        from websockets.sync.client import connect as ws_connect

        return LokiTailWs(ws_connect(self.tail_ws_url(query, limit)))


class LokiTailWs(object):

    def __init__(self, ws):
        self._ws = ws

    def messages(self):
        for message in self._ws:
            yield message

    def close(self):
        if self._ws:
            self._ws.close()
