import json
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.db import transaction
from django.test import TestCase
from django.utils import timezone

from common.utils.connection import RedisPubSub
from terminal.models import Task, Terminal
from terminal.ws import TerminalTaskWebsocket


class TaskDispatchTests(TestCase):
    def setUp(self) -> None:
        # The callbacks run inline here. Keep TestCase's enclosing transaction open.
        self.enterContext(patch('common.db.utils.close_old_connections'))
        self.terminal = Terminal.objects.create(name='target')
        self.socket = TerminalTaskWebsocket()
        self.socket.terminal = self.terminal
        self.send = self.enterContext(patch.object(TerminalTaskWebsocket, 'send', autospec=True))
        self.redis = self.enterContext(patch('common.utils.connection.get_redis_client')).return_value

    def sent_ids(self) -> list[str]:
        return [row['id'] for row in json.loads(self.send.call_args.kwargs['bytes_data'])]

    def test_targeted_event_queries_only_one_of_a_hundred_terminals_after_commit(self) -> None:
        with patch.object(RedisPubSub, 'subscribe', autospec=True) as subscribe, self.assertNumQueries(0):
            self.socket.watch_component_event()
            for index in range(99):
                other = TerminalTaskWebsocket()
                other.terminal = Terminal(name=f'other-{index}')
                other.watch_component_event()
        receivers = {call.args[0].ch: call.args[1] for call in subscribe.call_args_list}
        self.assertEqual(len(receivers), 100)
        with self.captureOnCommitCallbacks(execute=True):
            task = Task.objects.create(name='kill_session', args=str(uuid4()), terminal=self.terminal)
            self.redis.publish.assert_not_called()
        self.redis.publish.assert_called_once()
        channel, message = self.redis.publish.call_args.args
        self.assertEqual(json.loads(message), str(task.pk))
        with self.assertNumQueries(1):
            receivers[channel](json.loads(message))
            receivers[channel](json.loads(message))
        self.send.assert_called_once()
        self.assertIs(self.send.call_args.args[0], self.socket)
        self.assertEqual(self.sent_ids(), [str(task.pk)])

    def test_rollback_finished_and_unassigned_tasks_do_not_publish(self) -> None:
        with self.captureOnCommitCallbacks(execute=True), transaction.atomic():
            Task.objects.create(name='lock_session', args=str(uuid4()), terminal=self.terminal)
            transaction.set_rollback(True)
        with self.captureOnCommitCallbacks(execute=True):
            Task.objects.create(name='kill_session', args=str(uuid4()), terminal=None)
            Task.objects.create(name='kill_session', args=str(uuid4()), terminal=self.terminal, is_finished=True)
        self.redis.publish.assert_not_called()

    def test_malformed_or_misdirected_notifications_do_not_send_tasks(self) -> None:
        other = Terminal.objects.create(name='other')
        foreign = Task.objects.create(name='kill_session', args=str(uuid4()), terminal=other)
        local = Task.objects.create(name='kill_session', args=foreign.args, terminal=self.terminal)
        with self.assertNumQueries(0):
            for message in (None, '', 'bad-id', {'type': local.name, 'payload': {'id': str(local.pk)}}):
                self.socket.handle_task_event(message)
        self.socket.handle_task_event(str(foreign.pk))
        self.send.assert_not_called()
        self.socket.handle_task_event(str(local.pk))
        self.assertEqual(self.sent_ids(), [str(local.pk)])

    def test_snapshot_on_subscription_and_reconnect_deduplicates_queued_events(self) -> None:
        with patch.object(RedisPubSub, 'subscribe', autospec=True) as subscribe, self.assertNumQueries(0):
            self.socket.watch_component_event()
        snapshot = subscribe.call_args.kwargs['on_subscribe']
        receive = subscribe.call_args.args[1]
        task = Task.objects.create(name='kill_session', args=str(uuid4()), terminal=self.terminal)
        snapshot()
        with self.assertNumQueries(0):
            receive(str(task.pk))
        self.send.assert_called_once()
        self.assertEqual(self.sent_ids(), [str(task.pk)])
        missed = Task.objects.create(name='kill_session', args=str(uuid4()), terminal=self.terminal)
        snapshot()
        self.assertEqual(self.sent_ids(), [str(missed.pk)])

    def test_missed_lock_is_sent_before_unlock_and_failed_send_can_retry(self) -> None:
        lock = Task.objects.create(name='lock_session', args=str(uuid4()), terminal=self.terminal)
        unlock = Task.objects.create(name='unlock_session', args=lock.args, terminal=self.terminal)
        self.send.side_effect = [OSError('disconnected'), None]
        with self.assertRaises(OSError):
            self.socket.send_tasks_msg(unlock.pk)
        self.socket.send_tasks_msg(unlock.pk)
        self.assertEqual(self.sent_ids(), [str(lock.pk), str(unlock.pk)])

    def test_heartbeat_reconciles_only_recent_pending_tasks_at_intervals(self) -> None:
        task = Task.objects.create(name='kill_session', args=str(uuid4()), terminal=self.terminal)
        old = Task.objects.create(name='kill_session', args=str(uuid4()), terminal=self.terminal)
        Task.objects.filter(pk=old.pk).update(date_created=timezone.now() - timedelta(minutes=11))
        Task.objects.create(name='kill_session', args=str(uuid4()), terminal=self.terminal, is_finished=True)
        with patch('terminal.ws.StatSerializer.save'), patch('terminal.ws.monotonic') as clock:
            clock.return_value = self.socket._next_reconcile
            self.socket.handle_status({'sessions': []})
            self.assertEqual(self.sent_ids(), [str(task.pk)])
            with self.assertNumQueries(0):
                self.socket.handle_status({'sessions': []})
            clock.return_value += self.socket.reconcile_interval
            self.socket.handle_status({'sessions': []})
            self.assertEqual(self.send.call_count, 2)
            Task.objects.filter(pk=task.pk).update(is_finished=True)
            clock.return_value += self.socket.reconcile_interval
            self.socket.handle_status({'sessions': []})
            self.assertEqual(self.send.call_count, 2)
