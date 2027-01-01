"""Turn an event envelope into the HTTP request for each webhook format.

Requests are built at send time because bot signatures and the JumpServer
signature include a timestamp that receivers check for freshness.
"""
import base64
import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import quote_plus, urlsplit, urlunsplit

from django.conf import settings
from django.utils import translation
from django.utils.translation import gettext

from notifications.rendering import format_server_time
from .client import WebhookResponse
from .const import WebhookFormat, WebhookMethod
from .events import EventEnvelope, get_event_type
from .security import MAX_BODY_BYTES, render_body_template, validate_webhook_headers

if TYPE_CHECKING:
    from notifications.models import Webhook

SIGNATURE_HEADER = 'X-JMS-Signature'


@dataclass(frozen=True)
class PreparedRequest:
    method: str
    url: str
    headers: dict[str, str]
    content: bytes


def _dumps(value: Any) -> bytes:
    try:
        content = json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode()
    except (TypeError, ValueError) as exc:
        raise ValueError('Webhook body is not valid JSON.') from exc
    if len(content) > MAX_BODY_BYTES:
        raise ValueError('Webhook body is too large.')
    return content


def _party_display(party: dict | None) -> str:
    if not party:
        return ''
    name = party.get('name') or ''
    username = party.get('username') or ''
    if name and username and name != username:
        return f'{name}({username})'
    return name or username or party.get('id', '')


def _occurred_at_display(value: str) -> str:
    try:
        return format_server_time(datetime.fromisoformat(value))
    except (TypeError, ValueError):
        return value


def _summary(envelope: EventEnvelope) -> tuple[str, list[tuple[str, str]], str]:
    """Title, labelled lines and detail link for chat bot messages."""
    event_type = get_event_type(envelope['type'])
    title = str(event_type.label) if event_type else envelope['type']
    lines = []
    org = envelope.get('org')
    if org:
        lines.append((gettext('Organization'), org.get('name', '')))
    actor = _party_display(envelope.get('actor'))
    if actor:
        lines.append((gettext('User'), actor))
    resource = _party_display(envelope.get('resource'))
    if resource:
        lines.append((gettext('Resource'), resource))
    data = envelope.get('data') or {}
    for key, label in (event_type.summary_fields if event_type else ()):
        value = data.get(key)
        if value in (None, '', [], {}):
            continue
        if not isinstance(value, str):
            value = json.dumps(value, ensure_ascii=False)
        lines.append((str(label), value))
    lines.append((gettext('Time'), _occurred_at_display(envelope['occurred_at'])))
    return f'[JumpServer] {title}', lines, envelope.get('detail_url') or ''


def _feishu_locale() -> str:
    language = (settings.LANGUAGE_CODE or '').lower()
    if language.startswith('zh'):
        return 'zh_cn'
    if language.startswith('ja'):
        return 'ja_jp'
    return 'en_us'


def _feishu_body(envelope: EventEnvelope, secret: str) -> dict:
    title, lines, link = _summary(envelope)
    content = [[{'tag': 'text', 'text': f'{label}: {value}'}] for label, value in lines]
    if link:
        content.append([{'tag': 'a', 'text': gettext('View details'), 'href': link}])
    body: dict[str, Any] = {
        'msg_type': 'post',
        'content': {'post': {_feishu_locale(): {'title': title, 'content': content}}},
    }
    if secret:
        timestamp = str(int(time.time()))
        key = f'{timestamp}\n{secret}'.encode()
        body['timestamp'] = timestamp
        body['sign'] = base64.b64encode(hmac.new(key, b'', hashlib.sha256).digest()).decode()
    return body


def _markdown_text(envelope: EventEnvelope, line_sep: str) -> tuple[str, str]:
    title, lines, link = _summary(envelope)
    parts = [f'**{title}**'] + [f'{label}: {value}' for label, value in lines]
    if link:
        parts.append(f'[{gettext("View details")}]({link})')
    return title, line_sep.join(parts)


def _dingtalk_url(url: str, secret: str) -> str:
    if not secret:
        return url
    timestamp = str(int(time.time() * 1000))
    digest = hmac.new(secret.encode(), f'{timestamp}\n{secret}'.encode(), hashlib.sha256).digest()
    sign = quote_plus(base64.b64encode(digest).decode())
    parsed = urlsplit(url)
    query = f'{parsed.query}&' if parsed.query else ''
    query += f'timestamp={timestamp}&sign={sign}'
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, query, ''))


def _slack_escape(value: str) -> str:
    return value.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')


def _slack_body(envelope: EventEnvelope) -> dict:
    title, lines, link = _summary(envelope)
    parts = [f'*{_slack_escape(title)}*'] + [
        f'{_slack_escape(label)}: {_slack_escape(value)}' for label, value in lines
    ]
    if link:
        parts.append(f'<{link}|{_slack_escape(gettext("View details"))}>')
    return {'text': '\n'.join(parts)}


def custom_template_context(envelope: EventEnvelope) -> dict:
    event_type = get_event_type(envelope['type'])
    return {**envelope, 'type_label': str(event_type.label) if event_type else envelope['type']}


def jumpserver_signature(secret: str, timestamp: str, content: bytes) -> str:
    digest = hmac.new(secret.encode(), timestamp.encode() + b'.' + content, hashlib.sha256).hexdigest()
    return f'sha256={digest}'


def prepare_request(webhook: 'Webhook', envelope: EventEnvelope, delivery_id: str = '') -> PreparedRequest:
    fmt = webhook.format
    url = webhook.url
    # Raises WebhookValidationError if stored headers no longer pass the rules.
    headers = dict(validate_webhook_headers(webhook.headers or {}))
    method = webhook.method if fmt in (WebhookFormat.JUMPSERVER, WebhookFormat.CUSTOM) else WebhookMethod.POST

    with translation.override(settings.LANGUAGE_CODE):
        if fmt == WebhookFormat.JUMPSERVER:
            body: Any = envelope
        elif fmt == WebhookFormat.CUSTOM:
            body = render_body_template(webhook.body_template, custom_template_context(envelope))
        elif fmt in (WebhookFormat.FEISHU, WebhookFormat.LARK):
            body = _feishu_body(envelope, webhook.secret)
        elif fmt == WebhookFormat.DINGTALK:
            title, text = _markdown_text(envelope, '\n\n')
            body = {'msgtype': 'markdown', 'markdown': {'title': title, 'text': text}}
            url = _dingtalk_url(url, webhook.secret)
        elif fmt == WebhookFormat.WECOM:
            _, text = _markdown_text(envelope, '\n')
            body = {'msgtype': 'markdown', 'markdown': {'content': text}}
        elif fmt == WebhookFormat.SLACK:
            body = _slack_body(envelope)
        else:
            raise ValueError(f'Unsupported webhook format: {fmt}')

    content = _dumps(body)
    names = {name.lower() for name in headers}
    if 'content-type' not in names:
        headers['Content-Type'] = 'application/json; charset=utf-8'
    if 'user-agent' not in names:
        headers['User-Agent'] = 'JumpServer-Webhook/1'
    headers['X-JMS-Event'] = envelope['type']
    headers['X-JMS-Event-ID'] = envelope['id']
    if delivery_id:
        headers['X-JMS-Delivery-ID'] = str(delivery_id)
    if fmt in (WebhookFormat.JUMPSERVER, WebhookFormat.CUSTOM) and webhook.secret:
        timestamp = str(int(time.time()))
        headers['X-JMS-Timestamp'] = timestamp
        headers[SIGNATURE_HEADER] = jumpserver_signature(webhook.secret, timestamp, content)
    return PreparedRequest(method=method, url=url, headers=headers, content=content)


def check_response(fmt: str, response: WebhookResponse) -> tuple[bool, str]:
    """Bot platforms answer 200 with an error code in the body on failure."""
    if not 200 <= response.status < 300:
        return False, f'Webhook returned HTTP {response.status}.'
    if fmt not in (WebhookFormat.FEISHU, WebhookFormat.LARK, WebhookFormat.DINGTALK, WebhookFormat.WECOM):
        return True, ''
    try:
        data = json.loads(response.body or b'{}')
    except ValueError:
        return False, 'Bot returned an unreadable response.'
    if not isinstance(data, dict):
        return False, 'Bot returned an unreadable response.'
    if fmt in (WebhookFormat.FEISHU, WebhookFormat.LARK):
        code = data.get('code', data.get('StatusCode', 0))
        message = data.get('msg') or data.get('StatusMessage') or ''
    else:
        code = data.get('errcode', 0)
        message = data.get('errmsg') or ''
    if code in (0, '0', None):
        return True, ''
    return False, f'Bot rejected the message: {code} {message}'.strip()[:256]
