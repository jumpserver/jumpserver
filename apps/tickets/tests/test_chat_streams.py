import asyncio
import base64
import json
import time
from collections.abc import Callable
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from django.dispatch import Signal
from django.test import SimpleTestCase, override_settings

from tickets.chat import channels, delivery, lifespan, streams
from tickets.chat.lark_frames import Frame, ping
from tickets.chat.protocol import Click


@override_settings(XPACK_LICENSE_IS_VALID=True, AUTH_FEISHU=True, FEISHU_APP_ID='app',
                   FEISHU_APP_SECRET='secret', FEISHU_TICKET_APPROVAL=True)
class StreamTests(SimpleTestCase):
    async def test_fragmented_feishu_and_lark_commit_before_ack_then_enqueue(self) -> None:
        for channel in ('feishu', 'lark'):
            session = streams.Session(channel, 'signature', lambda: True)
            pk = uuid4()
            data = {'header': {'event_type': 'card.action.trigger', 'app_id': 'app', 'tenant_key': 'tenant',
                               'create_time': str(time.time_ns() // 1000)},
                    'event': {'operator': {'tenant_key': 'tenant', 'user_id': 'employee'},
                              'context': {'open_message_id': 'message'},
                              'action': {'value': {'card': str(pk), 'decision': 'approve'}}}}
            frame = Frame.FromString(ping(42))
            frame.method = 1
            frame.headers[0].value = 'event'
            frame.headers.add(key='sum', value='2')
            frame.headers.add(key='message_id', value='id')
            seq = frame.headers.add(key='seq', value='1')
            raw = json.dumps(data).encode()
            ws = AsyncMock()
            order = []
            session.record = AsyncMock(side_effect=lambda _: order.append('record') or str(pk))
            ws.send.side_effect = lambda _: order.append('ack')
            with override_settings(LARK_APP_ID='app'), patch.object(
                    delivery.process_click, 'delay', side_effect=lambda _: order.append('process')):
                frame.payload = raw[16:]
                await session.receive(ws, frame.SerializeToString())
                ws.send.assert_not_called()
                seq.value = '0'
                frame.payload = raw[:16]
                await session.receive(ws, frame.SerializeToString())
            self.assertEqual(order, ['record', 'ack', 'process'])
            session.record.assert_awaited_once_with(Click(pk, 'employee', 'approve', 'message'))
            response = Frame.FromString(ws.send.call_args.args[0])
            self.assertEqual(response.service, 42)
            result = json.loads(response.payload)
            self.assertEqual(result['code'], 200)
            self.assertEqual(json.loads(base64.b64decode(result['data']))['toast']['type'], 'info')

    async def test_dingtalk_ping_card_and_disconnect(self) -> None:
        session = streams.Session('dingtalk', 'signature', lambda: True)
        session.record = AsyncMock(return_value='')
        ws = AsyncMock()
        frame = {'type': 'SYSTEM', 'headers': {'topic': 'ping', 'messageId': 'id'}, 'data': '{"ping":1}'}
        await session.receive(ws, json.dumps(frame))
        self.assertEqual(json.loads(ws.send.call_args.args[0])['data'], frame['data'])
        frame['headers']['topic'] = 'disconnect'
        with self.assertRaises(ConnectionError):
            await session.receive(ws, json.dumps(frame))
        pk = uuid4()
        params = {'decision': 'approve.proof'}
        event = {'type': 'actionCallback', 'userId': 'alice', 'outTrackId': str(pk),
                 'content': json.dumps({'cardPrivateData': {'params': params}})}
        await session.receive(ws, json.dumps({'type': 'CALLBACK', 'headers': {
            'topic': streams.DING_TOPIC, 'messageId': 'second'}, 'data': json.dumps(event)}))
        session.record.assert_awaited_with(Click(pk, 'alice', 'approve.proof'))
        self.assertEqual(json.loads(ws.send.call_args.args[0])['headers']['messageId'], 'second')

    async def test_slack_ack_and_no_ack_if_persistence_fails(self) -> None:
        session = streams.Session('slack', 'signature', lambda: True)
        ws = AsyncMock()
        pk = uuid4()
        raw = json.dumps({'type': 'interactive', 'envelope_id': 'env', 'payload': {
            'type': 'block_actions', 'user': {'id': 'alice'}, 'container': {'channel_id': 'dm', 'message_ts': 'ts'},
            'actions': [{'action_id': 'reject', 'value': str(pk)}]}})
        session.record = AsyncMock(side_effect=[ConnectionError(), str(pk)])
        with self.assertRaises(ConnectionError):
            await session.receive(ws, raw)
        ws.send.assert_not_called()
        with patch.object(delivery.process_click, 'delay') as process:
            await session.receive(ws, raw)
            process.assert_called_once_with(str(pk))
        session.record.assert_awaited_with(Click(pk, 'alice', 'reject', 'ts', 'dm'))
        self.assertEqual(json.loads(ws.send.call_args.args[0]), {'envelope_id': 'env'})
        with self.assertRaises(ConnectionError):
            await session.receive(ws, '{"type":"disconnect"}')

    @override_settings(AUTH_WECOM=True, WECOM_TICKET_APPROVAL=True, WECOM_BOT_ID='bot', WECOM_CORPID='corp',
                       WECOM_BOT_SECRET='secret')
    async def test_bot_uses_request_id_and_records_only_acknowledged_updates(self) -> None:
        session = streams.Session('wecom', channels.fingerprint('wecom'), lambda: True)
        pk = uuid4()
        session.record = AsyncMock(return_value=str(pk))
        ws = AsyncMock()
        body = {'msgtype': 'event', 'aibotid': 'bot', 'from': {'userid': 'employee', 'corpid': 'corp'},
                'event': {'eventtype': 'template_card_event',
                          'template_card_event': {'task_id': str(pk), 'event_key': 'approve'}}}
        with patch.object(delivery, 'bot_result', return_value=({'template_card': {}}, 'approved')), \
             patch.object(delivery, 'bot_updated') as update:
            await session.bot_event(ws, {'cmd': 'aibot_event_callback', 'headers': {'req_id': 'click'}, 'body': body})
            session.record.assert_awaited_once_with(Click(pk, 'employee', 'approve'))
            sent = json.loads(ws.send.call_args.args[0])
            self.assertEqual(sent['cmd'], 'aibot_respond_update_msg')
            self.assertEqual(sent['headers']['req_id'], 'click')
            update.assert_not_called()
            await session.bot_event(ws, {'headers': {'req_id': 'click'}, 'errcode': 0})
            update.assert_called_once_with(str(pk), 'approved')

    async def test_two_workers_one_lease_and_takeover(self) -> None:
        with override_settings(FEISHU_APP_ID=uuid4().hex):
            first, second = [lifespan.Listener('feishu', channels.fingerprint('feishu')) for _ in range(2)]
            lock = await asyncio.to_thread(first.acquire)
            self.assertTrue(lock)
            try:
                self.assertIsNone(await asyncio.to_thread(second.acquire))
                self.assertTrue(await asyncio.to_thread(lock.reacquire))
            finally:
                await asyncio.to_thread(lock.release)
            next_lock = await asyncio.to_thread(second.acquire)
            self.assertTrue(next_lock)
            await asyncio.to_thread(next_lock.release)
            with self.assertRaises(ConnectionError):
                streams.Session('feishu', first.signature, first.owned).check_owner()

    async def test_backoff_and_no_retry_storm_on_invalid_credentials(self) -> None:
        listener = lifespan.Listener('feishu', channels.fingerprint('feishu'))
        listener.expires = time.monotonic() + 20
        with patch.object(streams.Session, 'run', new=AsyncMock(side_effect=[
                ConnectionError(), ConnectionError(), streams.InvalidCredentials()])) as run, \
             patch.object(lifespan.random, 'uniform', return_value=0) as jitter:
            task = asyncio.create_task(listener.maintain())
            try:
                async with asyncio.timeout(2):
                    while listener.status != 'auth_error':
                        await asyncio.sleep(0.001)
                self.assertEqual(run.await_count, 3)
                self.assertEqual([call.args for call in jitter.call_args_list], [(0.5, 1), (1.0, 2)])
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_revocation_closes_idle_session_and_releases_lease(self) -> None:
        listener = lifespan.Listener('feishu', channels.fingerprint('feishu'))
        listener.expires = time.monotonic() + 30
        connected, closed = asyncio.Event(), asyncio.Event()

        async def idle(ready: Callable[[], None]) -> None:
            ready()
            connected.set()
            try:
                await asyncio.Event().wait()
            finally:
                closed.set()

        lock = Mock()
        with patch.object(lifespan, 'RENEW_INTERVAL', 0.02), patch.object(lifespan, 'cache') as cache, \
             patch.object(streams.Session, 'run', new=AsyncMock(side_effect=idle)) as run:
            async with asyncio.TaskGroup() as group:
                lead = group.create_task(listener.lead(lock))
                await asyncio.wait_for(connected.wait(), 2)
                with override_settings(XPACK_LICENSE_IS_VALID=False):
                    await asyncio.wait_for(lead, 2)
                    await listener.maintain()
                    self.assertTrue(closed.is_set())
            run.assert_awaited_once()
            cache.delete.assert_called_once_with(listener.status_key)
            lock.release.assert_called_once_with()

    async def test_periodic_check_stops_and_restarts_without_settings_events(self) -> None:
        started, stopped = asyncio.Event(), asyncio.Event()

        async def listen(instance: lifespan.Listener) -> None:
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        validate = Mock(return_value=True)
        with patch.object(lifespan, 'REFRESH_INTERVAL', 0.02), patch.object(lifespan, 'refresh_settings'), \
             patch.object(lifespan.Listener, 'run', listen), patch.object(channels, 'import_string', return_value=validate):
            with override_settings(XPACK_LICENSE_IS_VALID=False):
                supervisor = asyncio.create_task(lifespan.supervise(asyncio.Event()))
                try:
                    async with asyncio.timeout(3):
                        await asyncio.sleep(0)
                        validate.assert_not_called()
                        self.assertFalse(started.is_set())
                        with override_settings(XPACK_LICENSE_IS_VALID=True):
                            await started.wait()
                            started.clear()
                            validate.return_value = False
                            await stopped.wait()
                            self.assertFalse(started.is_set())
                            validate.return_value = True
                            await started.wait()
                finally:
                    supervisor.cancel()
                    await asyncio.gather(supervisor, return_exceptions=True)

    @override_settings(FEISHU_TICKET_APPROVAL=False)
    async def test_lifespan_start_disabled_then_enable_rotate_disable_and_shutdown(self) -> None:
        setting_changed = Signal()
        self.enterContext(patch.object(channels, 'check_license', return_value=True))
        self.enterContext(patch.object(lifespan, 'setting_changed', setting_changed))
        incoming = asyncio.Queue()
        sent = asyncio.Queue()
        started = asyncio.Queue()
        stopped = asyncio.Queue()

        async def listen(instance: lifespan.Listener) -> None:
            await started.put(instance.signature)
            try:
                await asyncio.Event().wait()
            finally:
                await stopped.put(instance.signature)

        with patch.object(lifespan.Listener, 'run', listen), patch.object(channels, 'APP_FIELDS', {'feishu': ('FEISHU_APP_ID',)}):
            app = asyncio.create_task(lifespan.lifespan({}, incoming.get, sent.put))
            await incoming.put({'type': 'lifespan.startup'})
            async with asyncio.timeout(5):
                self.assertEqual(await sent.get(), {'type': 'lifespan.startup.complete'})
                self.assertTrue(started.empty())
                with override_settings(FEISHU_TICKET_APPROVAL=True):
                    setting_changed.send(sender=Mock, name='FEISHU_TICKET_APPROVAL')
                    original = await started.get()
                    with override_settings(FEISHU_APP_SECRET='changed'):
                        setting_changed.send(sender=Mock, name='FEISHU_APP_SECRET')
                        self.assertEqual(await stopped.get(), original)
                        rotated = await started.get()
                        self.assertNotEqual(original, rotated)
                setting_changed.send(sender=Mock, name='FEISHU_TICKET_APPROVAL')
                self.assertEqual(await stopped.get(), rotated)
                await incoming.put({'type': 'lifespan.shutdown'})
                await app
                self.assertEqual(await sent.get(), {'type': 'lifespan.shutdown.complete'})
