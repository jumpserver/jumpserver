from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from celery.concurrency.prefork import TaskPool as PreforkPool
from celery.concurrency.thread import TaskPool as ThreadPool

from ops.celery import decorator, monitor_control
from ops.celery.monitor import safe_task
from ops.celery.thread_pool import TaskPool as WakingThreadPool


class MonitorStopTests(TestCase):
    def setUp(self) -> None:
        self.task = Mock(id='job', worker_pid=123, time_start=1, delivery_info={}, acknowledged=True)
        self.task.name = 'ops.tasks.run_ops_job_execution'
        self.state = SimpleNamespace(consumer=SimpleNamespace(
            pool=ThreadPool(limit=1), controller=SimpleNamespace(concurrency=1),
            task_consumer=SimpleNamespace(queues=[]),
            timer=SimpleNamespace(schedule=SimpleNamespace(_queue=[])),
        ))
        self.addCleanup(self.state.consumer.pool.on_stop)
        self.enterContext(patch.multiple(
            monitor_control.worker_state, requests={'job': self.task},
            active_requests={self.task}, reserved_requests=set(),
        ))
        self.revoke = self.enterContext(patch.object(monitor_control, 'revoke'))

    def can_stop(self) -> bool:
        snapshot = monitor_control.jms_monitor_snapshot(self.state)
        return safe_task(snapshot['active'][0])['can_stop']

    def stop(self, mode: str = 'running') -> str:
        return monitor_control.jms_stop_task(self.state, 'job', mode)['status']

    def test_thread_without_cancellation_is_hidden_and_rejected(self) -> None:
        self.assertFalse(self.can_stop())
        self.assertEqual(self.stop(), 'unsupported_pool')
        self.revoke.assert_not_called()

    def test_thread_only_advertises_cancellation_during_cooperative_work(self) -> None:
        with patch.object(decorator, 'current_task', Mock(request=Mock(id='job'))):
            with self.assertRaises(RuntimeError), decorator.cancellable_task():
                self.assertTrue(self.can_stop())
                self.assertEqual(self.stop(), 'revoke_requested')
                self.revoke.assert_called_once_with(self.state, 'job', terminate=False)
                raise RuntimeError
        self.assertFalse(self.can_stop())
        self.assertEqual(self.stop(), 'unsupported_pool')

    def test_waking_thread_pool_supports_cooperative_cancellation(self) -> None:
        pool = WakingThreadPool(limit=1)
        self.addCleanup(pool.on_stop)
        self.state.consumer.pool = pool
        self.assertEqual(monitor_control.pool_name(pool), 'threads')
        self.assertFalse(self.can_stop())
        with patch.object(decorator, 'current_task', Mock(request=Mock(id='job'))), decorator.cancellable_task():
            self.assertTrue(self.can_stop())
            self.assertEqual(self.stop(), 'revoke_requested')
            self.revoke.assert_called_once_with(self.state, 'job', terminate=False)
        self.assertFalse(self.can_stop())

    def test_prefork_uses_termination(self) -> None:
        self.state.consumer.pool = PreforkPool(limit=1)
        self.assertTrue(self.can_stop())
        self.assertEqual(self.stop(), 'termination_requested')
        self.revoke.assert_called_once_with(self.state, 'job', terminate=True, signal='SIGTERM')

    def test_waiting_thread_still_allows_revoke(self) -> None:
        self.task.time_start = None
        with patch.object(monitor_control.worker_state, 'active_requests', set()):
            self.task._apply_result = None
            self.assertEqual(self.stop('waiting'), 'revoke_requested')
        self.revoke.assert_called_once_with(self.state, 'job', terminate=False)

    def test_unknown_capability_is_hidden(self) -> None:
        self.state.consumer.pool = object()
        self.assertFalse(self.can_stop())
        self.assertFalse(safe_task({})['can_stop'])
        self.assertFalse(safe_task({'can_stop': 'false'})['can_stop'])
