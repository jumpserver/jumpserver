"""Card actions received over authenticated, outbound provider sessions."""
import hmac
import json
import time
from dataclasses import dataclass
from uuid import UUID

from django.conf import settings


@dataclass(frozen=True)
class Click:
    card: UUID
    actor: str
    action: str
    message_id: str = ''
    conversation: str = ''


def same(actual: object, expected: str) -> None:
    if not isinstance(actual, str) or not expected or not hmac.compare_digest(actual.encode(), expected.encode()):
        raise ValueError('Invalid card identity')


def lark(data: dict, channel: str) -> Click | None:
    header = data['header']
    if header['event_type'] != 'card.action.trigger':
        return None
    same(header['app_id'], getattr(settings, channel.upper() + '_APP_ID'))
    # Current card callbacks use microseconds; older envelopes use milliseconds.
    stamp = int(header['create_time'])
    if abs(time.time() - stamp / (1_000_000 if stamp >= 10**15 else 1000)) > 300:
        raise ValueError('Expired card event')
    event = data['event']
    same(event['operator']['tenant_key'], header['tenant_key'])
    value = event['action']['value']
    return Click(UUID(value['card']), event['operator']['user_id'], value['decision'],
                 message_id=event['context']['open_message_id'])


def slack(event: dict) -> Click | None:
    if event['type'] != 'block_actions':
        return None
    action = event['actions'][0]
    if action['action_id'] == 'ticket_details':
        return None
    return Click(UUID(action['value']), event['user']['id'], action['action_id'],
                 message_id=event['container']['message_ts'], conversation=event['container']['channel_id'])


def dingtalk(data: dict) -> Click | None:
    if data['type'] != 'actionCallback':
        return None
    value = json.loads(data['content'])['cardPrivateData']
    return Click(UUID(data['outTrackId']), data['userId'], value['params']['decision'])


def wecom(body: dict) -> Click | None:
    event = body.get('event', {})
    if body['msgtype'] != 'event' or event.get('eventtype') != 'template_card_event':
        return None
    same(body['aibotid'], settings.WECOM_BOT_ID)
    sender = body['from']
    same(sender.get('corpid', settings.WECOM_CORPID), settings.WECOM_CORPID)
    detail = event['template_card_event']
    return Click(UUID(detail['task_id']), sender['userid'], detail['event_key'])
