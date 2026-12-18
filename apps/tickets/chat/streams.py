"""Provider-specific parts of the outbound ticket approval connections."""
import asyncio
import json
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse
from uuid import uuid4

import requests
from channels.db import database_sync_to_async
from django.conf import settings
from django.utils.translation import gettext
from websockets.legacy.client import WebSocketClientProtocol, connect

from common.utils import get_logger
from tickets.models import TicketChatCard
from . import channels, delivery, protocol
from .protocol import Click

logger = get_logger(__name__)
DING_TOPIC = '/v1.0/card/instances/callback'


class InvalidCredentials(Exception):
    pass


def endpoint(channel: str) -> tuple[str, int]:
    if channel == 'wecom':
        return 'wss://openws.work.weixin.qq.com', 30
    if channel == 'slack':
        response = requests.post('https://slack.com/api/apps.connections.open', timeout=5,
                                 headers={'Authorization': 'Bearer ' + settings.SLACK_APP_TOKEN})
    elif channel == 'dingtalk':
        response = requests.post('https://api.dingtalk.com/v1.0/gateway/connections/open', timeout=5, json={
            'clientId': settings.DINGTALK_APPKEY, 'clientSecret': settings.DINGTALK_APPSECRET, 'ua': 'JumpServer',
            'subscriptions': [{'type': 'CALLBACK', 'topic': DING_TOPIC}],
        })
    else:
        host = 'open.feishu.cn' if channel == 'feishu' else 'open.larksuite.com'
        response = requests.post(f'https://{host}/callback/ws/endpoint', timeout=5, headers={'locale': 'zh'}, json={
            'AppID': getattr(settings, channel.upper() + '_APP_ID'),
            'AppSecret': getattr(settings, channel.upper() + '_APP_SECRET'),
        })
    if response.status_code in (401, 403):
        raise InvalidCredentials
    data = response.json()
    if data.get('code') in (403, 514, 1000040344, 1000040345, 'invalidClientId', 'invalidClientSecret') or data.get('error') in (
            'invalid_auth', 'not_authed', 'token_revoked', 'missing_scope', 'not_allowed_token_type'):
        raise InvalidCredentials
    response.raise_for_status()
    if channel == 'slack':
        return data['url'], 0
    if channel == 'dingtalk':
        return data['endpoint'] + '?' + urlencode({'ticket': data['ticket']}), 0
    config = data['data'].get('ClientConfig') or {}
    return data['data']['URL'], int(config.get('PingInterval') or 120)


def bot_frame(command: str, body: dict | None = None, request_id: str = '') -> str:
    frame: dict[str, Any] = {'cmd': command, 'headers': {'req_id': request_id or command + '_' + uuid4().hex}}
    if body is not None:
        frame['body'] = body
    return json.dumps(frame)


async def authenticate(ws: WebSocketClientProtocol, channel: str) -> None:
    if channel == 'wecom':
        request_id = 'aibot_subscribe_' + uuid4().hex
        await ws.send(bot_frame('aibot_subscribe', {
            'bot_id': settings.WECOM_BOT_ID, 'secret': settings.WECOM_BOT_SECRET,
        }, request_id))
        response = json.loads(await ws.recv())
        protocol.same(response['headers']['req_id'], request_id)
        if response['errcode'] in (-1, 45009, 846609):
            raise ConnectionError
        if response['errcode'] != 0:
            raise InvalidCredentials
    elif channel == 'slack':
        if json.loads(await ws.recv())['type'] != 'hello':
            raise ConnectionError


async def heartbeat(ws: WebSocketClientProtocol, channel: str, url: str, interval: int, pong: asyncio.Event) -> None:
    # The websocket library also detects dead TCP sessions using protocol-level Ping/Pong.
    while True:
        pong.clear()
        if channel == 'wecom':
            await ws.send(bot_frame('ping'))
        else:
            from .lark_frames import ping
            service = int(parse_qs(urlparse(url).query)['service_id'][0])
            await ws.send(ping(service))
        await asyncio.sleep(max(interval, 1))
        if not pong.is_set():
            raise ConnectionError('Provider heartbeat timed out')


def ding_reply(frame: dict) -> str:
    headers = {'messageId': frame['headers']['messageId'], 'contentType': 'application/json'}
    data = frame['data'] if frame['type'] == 'SYSTEM' else '{}'
    return json.dumps({'code': 200, 'headers': headers, 'message': 'OK', 'data': data})


class Session:
    def __init__(self, channel: str, signature: str, owned: Callable[[], bool]) -> None:
        self.channel = channel
        self.signature = signature
        self.owned = owned
        self.pong = asyncio.Event()
        self.bot_receipts: dict[str, tuple[str, str, float]] = {}
        if channel in ('feishu', 'lark'):
            from .lark_frames import Frames
            self.frames = Frames(self.pong.set)

    def check_owner(self) -> None:
        if not self.owned() or channels.fingerprint(self.channel) != self.signature:
            raise ConnectionError

    async def record(self, click: Click | None) -> str:
        if click is None:
            return ''
        self.check_owner()
        return await database_sync_to_async(delivery.record_click)(self.channel, click, self.signature)

    async def receive(self, ws: WebSocketClientProtocol, raw: str | bytes) -> None:
        if self.channel in ('feishu', 'lark'):
            from .lark_frames import reply
            if not isinstance(raw, bytes):
                return
            start = time.monotonic()
            result = self.frames.decode(raw)
            if not result:
                return
            frame, data = result
            card_id = await self.record(protocol.lark(data, self.channel))
            toast = gettext('Processing approval') if card_id else ''
            await ws.send(reply(frame, int((time.monotonic() - start) * 1000), toast))
        else:
            frame = json.loads(raw)
            if self.channel == 'wecom':
                await self.bot_event(ws, frame)
                return
            if self.channel == 'slack':
                if frame['type'] == 'disconnect':
                    raise ConnectionError
                if 'envelope_id' not in frame:
                    return
                click = protocol.slack(frame['payload']) if frame['type'] == 'interactive' else None
                card_id = await self.record(click)
                await ws.send(json.dumps({'envelope_id': frame['envelope_id']}))
            else:
                topic = frame['headers']['topic']
                if frame['type'] == 'SYSTEM' and topic == 'disconnect':
                    raise ConnectionError
                click = None
                if frame['type'] == 'CALLBACK' and topic == DING_TOPIC:
                    click = protocol.dingtalk(json.loads(frame['data']))
                card_id = await self.record(click)
                await ws.send(ding_reply(frame))
        if card_id:
            # The durable decision is recoverable even if the broker fails after the ACK.
            try:
                await asyncio.to_thread(delivery.process_click.delay, card_id)
            except Exception:
                logger.warning('Could not queue approval for card %s, will retry during reconciliation', card_id)

    async def bot_sender(self, ws: WebSocketClientProtocol) -> None:
        while True:
            self.check_owner()
            now = time.monotonic()
            if any(now - sent > 10 for _, _, sent in self.bot_receipts.values()):
                raise ConnectionError('WeCom acknowledgement timed out')
            pending = await database_sync_to_async(delivery.claim_bot_card)()
            if not pending:
                await asyncio.sleep(2)
                continue
            card_id, body = pending
            self.check_owner()
            request_id = 'aibot_send_msg_' + uuid4().hex
            self.bot_receipts[request_id] = (card_id, '', time.monotonic())
            await ws.send(bot_frame('aibot_send_msg', body, request_id))
            await asyncio.sleep(0.1)

    async def bot_event(self, ws: WebSocketClientProtocol, frame: dict) -> None:
        request_id = frame['headers']['req_id']
        if 'errcode' in frame:
            if frame['errcode'] == 846609:
                raise ConnectionError('WeCom session expired')
            if request_id.startswith('ping_') and frame['errcode'] == 0:
                self.pong.set()
                return
            receipt = self.bot_receipts.pop(request_id, None)
            if receipt:
                card_id, state, _ = receipt
                if not state:
                    await database_sync_to_async(delivery.bot_sent)(card_id, frame['errcode'] == 0)
                elif frame['errcode'] == 0:
                    await database_sync_to_async(delivery.bot_updated)(card_id, state)
            return
        if frame.get('cmd') != 'aibot_event_callback':
            return
        if frame['body'].get('event', {}).get('eventtype') == 'disconnected_event':
            raise ConnectionError
        card_id = await self.record(protocol.wecom(frame['body']))
        if not card_id:
            return
        result = await database_sync_to_async(delivery.bot_result)(card_id)
        if result:
            body, state = result
            self.check_owner()
            self.bot_receipts[request_id] = (card_id, state, time.monotonic())
            await ws.send(bot_frame('aibot_respond_update_msg', body, request_id))

    async def reconcile(self) -> None:
        while True:
            try:
                await database_sync_to_async(delivery.recover, thread_sensitive=False)(self.channel)
            except Exception:
                logger.warning('Unable to reconcile %s approval cards', self.channel)
            await asyncio.sleep(60)

    async def run(self, ready: Callable[[], None]) -> None:
        url, interval = await asyncio.to_thread(endpoint, self.channel)
        if urlparse(url).scheme != 'wss':
            raise ValueError('Insecure endpoint')
        self.check_owner()
        async with connect(url, open_timeout=8, close_timeout=1, ping_interval=20, ping_timeout=10) as ws:
            async with asyncio.timeout(8):
                await authenticate(ws, self.channel)
            self.check_owner()
            ready()
            async with asyncio.TaskGroup() as group:
                group.create_task(self.reconcile())
                if interval:
                    group.create_task(heartbeat(ws, self.channel, url, interval, self.pong))
                if self.channel == 'wecom':
                    group.create_task(self.bot_sender(ws))
                async for raw in ws:
                    try:
                        await self.receive(ws, raw)
                    except (KeyError, ValueError, TypeError, IndexError, AttributeError, TicketChatCard.DoesNotExist):
                        logger.warning('Ignored invalid %s approval event', self.channel)
                raise ConnectionError  # A graceful remote close also needs a fresh connection.
