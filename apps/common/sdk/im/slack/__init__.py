from html import escape
from typing import Any

import mistune
import requests
from requests import exceptions as req_exce
from django.conf import settings
from django.utils.translation import gettext_lazy as _
from rest_framework.exceptions import APIException

from common.sdk.im import exceptions as exce
from common.sdk.im.mixin import DEFAULT_HTTP_TIMEOUT, TimeoutType
from common.sdk.im.utils import sanitize_url
from common.utils.common import get_logger
from jumpserver.utils import get_current_request
from users.utils import construct_user_email, flatten_dict, map_attributes

logger = get_logger(__name__)

SLACK_REDIRECT_URI_SESSION_KEY = '_slack_redirect_uri'


class URL:
    AUTHORIZE = 'https://slack.com/oauth/v2/authorize'
    ACCESS_TOKEN = 'https://slack.com/api/oauth.v2.access'
    GET_USER_INFO_BY_USER_ID = 'https://slack.com/api/users.info'
    SEND_MESSAGE = 'https://slack.com/api/chat.postMessage'
    AUTH_TEST = 'https://slack.com/api/auth.test'


class SlackRenderer(mistune.HTMLRenderer):
    def heading(self, text, level, **attrs):
        return '*' + text + '*\n'

    def strong(self, text):
        return '*' + text + '*'

    def list(self, text, *args, **kwargs):
        lines = text.split('\n')
        for i, line in enumerate(lines):
            if not line:
                continue
            prefix = '• '
            lines[i] = prefix + line[4:-5]
        return '\n'.join(lines)

    @staticmethod
    def block_code(code: str, info: str | None = None) -> str:
        return f'```\n{escape(code, quote=False)}```'

    def link(self, text, url, title=None):
        url = self.safe_url(url)
        if title or text:
            label = str(title or text).strip()
            return f'<{url}|{label}>'
        return f'<{url}>'

    def paragraph(self, text):
        return f'{text.strip()}\n'

    def linebreak(self):
        return '\n'


class SlackRequests:
    default_timeout: TimeoutType = DEFAULT_HTTP_TIMEOUT

    def __init__(
        self,
        client_id: str | None = None,
        client_secret: str | None = None,
        bot_token: str | None = None,
        timeout: TimeoutType | None = None,
    ) -> None:
        self._client_id = client_id
        self._client_secret = client_secret
        self._bot_token = bot_token
        self._timeout = self.default_timeout if timeout is None else timeout
        self.access_token = None
        self.user_id = None

    def add_token(self, headers, with_bot_token, with_access_token):
        if with_access_token:
            headers.update({'Authorization': f'Bearer {self.access_token}'})
        if with_bot_token:
            headers.update({'Authorization': f'Bearer {self._bot_token}'})

    def request(
        self,
        method: str,
        url: str,
        with_bot_token: bool = True,
        with_access_token: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any]:
        headers = kwargs.pop('headers', {})
        self.add_token(headers, with_bot_token=with_bot_token, with_access_token=with_access_token)
        if kwargs.get('timeout') is None:
            kwargs['timeout'] = self._timeout

        func_handler = getattr(requests, method, requests.get)
        try:
            response = func_handler(url, headers=headers, **kwargs)
        except req_exce.RequestException as e:
            logger.error(
                'Slack HTTP request failed: method=%s url=%s error=%s',
                method, sanitize_url(url), type(e).__name__,
            )
            raise exce.NetError from None
        data = response.json()
        if not data.get('ok'):
            raise APIException(
                detail=data.get('error', _('Unknown error occur'))
            )
        return data

    def request_access_token(self, code):
        request = get_current_request()
        data = {
            'code': code, 'client_id': self._client_id, 'client_secret': self._client_secret,
            'grant_type': 'authorization_code',
            'redirect_uri': request.session.get(SLACK_REDIRECT_URI_SESSION_KEY)
        }
        response = self.request(
            'post', url=URL().ACCESS_TOKEN, data=data, with_bot_token=False
        )
        self.access_token = response['access_token']
        self.user_id = response['authed_user']['id']


class Slack:

    def __init__(
        self,
        client_id: str | None = None,
        client_secret: str | None = None,
        bot_token: str | None = None,
        timeout: TimeoutType | None = None,
        **kwargs: Any,
    ) -> None:
        self._client = SlackRequests(
            client_id=client_id, client_secret=client_secret, bot_token=bot_token, timeout=timeout
        )
        self.markdown = mistune.Markdown(renderer=SlackRenderer())

    @property
    def attributes(self):
        return settings.SLACK_RENAME_ATTRIBUTES

    def get_user_id_by_code(self, code):
        self._client.request_access_token(code)
        response = self._client.request(
            'get', f'{URL().GET_USER_INFO_BY_USER_ID}?user={self._client.user_id}',
            with_bot_token=False, with_access_token=True
        )
        return self._client.user_id, response['user']

    def is_valid(self):
        return self._client.request('post', URL().AUTH_TEST)

    def convert_to_markdown(self, message: str) -> dict[str, list[dict]]:
        state = mistune.BlockState()
        message = message.replace('\r\n', '\n').replace('\r', '\n')
        state.process(message.removesuffix('\n') + '\n')
        # Parse fences across lines, but keep each notification field in its own section.
        self.markdown.block.parse(state, rules=['fenced_code'])
        blocks = []
        for token in state.tokens:
            if token['type'] == 'block_code':
                code = token['raw']
                text = SlackRenderer.block_code(code)
                # A mrkdwn section allows 3000 characters and cannot escape a closing fence.
                if len(text) > 3000 or '```' in code:
                    blocks.append({'type': 'rich_text', 'elements': [{
                        'type': 'rich_text_preformatted',
                        'elements': [{'type': 'text', 'text': code.removesuffix('\n')}],
                    }]})
                    continue
                sections = [text]
            else:
                sections = (self.markdown(line) for line in token['text'].split('\n'))
            for section in sections:
                if not section:
                    continue
                if section.startswith('<hr />'):
                    blocks.append({'type': 'divider'})
                else:
                    blocks.append({'type': 'section', 'text': {'type': 'mrkdwn', 'text': section}})
        return {'blocks': blocks}

    def send_text(self, user_ids, msg_body):
        body = self.convert_to_markdown(msg_body)
        logger.info(f'Slack send text: user_ids={user_ids}')
        for user_id in user_ids:
            body['channel'] = user_id
            try:
                self._client.request('post', URL().SEND_MESSAGE, json=body)
            except APIException as e:
                # 只处理可预知的错误
                logger.exception(e)

    @staticmethod
    def default_user_detail(data, user_id):
        username = data.get('id', user_id)
        username = data.get('name', username)
        name = data.get('real_name', username)
        email = data.get('profile.email')
        email = construct_user_email(username, email)
        return {
            'username': username, 'name': name, 'email': email
        }

    def get_user_detail(self, user_id, **kwargs):
        # https://api.slack.com/methods/users.info
        # get_user_id_by_code 已经返回个人信息，这里直接解析
        data = kwargs['other_info']
        data['user_id'] = user_id
        info = flatten_dict(data)
        default_detail = self.default_user_detail(data, user_id)
        detail = map_attributes(default_detail, info, self.attributes)
        return detail
